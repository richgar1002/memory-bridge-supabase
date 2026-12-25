"""
Memory Bridge API - Production REST API
FastAPI server with JWT auth, background tasks, agent task queue, conflict resolution.
"""

import hashlib
import os
import time
import uuid
import logging
from collections import defaultdict
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Optional, List

from fastapi import FastAPI, HTTPException, Depends, Header, BackgroundTasks, Request
from pydantic import BaseModel

from supabase import create_client, Client
from client import create_memory_client, MemoryClient

# Module-level logger
logger = logging.getLogger(__name__)

# Request-scoped correlation ID set by middleware
_request_id_var: ContextVar[str] = ContextVar("request_id", default="no-request-id")


def get_request_id() -> str:
    """Return the current request's correlation ID."""
    return _request_id_var.get()


# ---------------------------------------------------------------------------
# Per-user sliding-window rate limiter (in-memory; single-process only).
# For multi-worker deployments, back this with Redis via the same interface.
# ---------------------------------------------------------------------------
_rate_buckets: dict = defaultdict(list)
_rate_lock = Lock()


def _check_rate_limit(key: str, limit: int, window: int = 60) -> bool:
    now = time.time()
    with _rate_lock:
        ts = _rate_buckets[key]
        ts[:] = [t for t in ts if now - t < window]
        if len(ts) >= limit:
            return False
        ts.append(now)
        return True


def _rate_limiter(env_var: str, default: int, prefix: str):
    """Factory returning a FastAPI dependency that enforces a per-user rate limit.

    Limit and window are read from env_var on every request so they can be
    changed without a redeploy (takes effect on next request).
    """
    def dep(request: Request) -> None:
        limit = int(os.getenv(env_var, str(default)))
        auth = request.headers.get("authorization", "")
        bucket = hashlib.sha256(auth.encode()).hexdigest()[:16] if auth else "anon"
        if not _check_rate_limit(f"{prefix}:{bucket}", limit):
            raise HTTPException(
                status_code=429,
                detail="Rate limit exceeded",
                headers={"Retry-After": "60"},
            )
    return dep


def _configure_logging() -> None:
    """Configure structured logging with request_id per log record.

    Idempotent: only adds the handler once (safe for reload/re-import).
    """
    # Guard against duplicate handlers on reload/re-import
    for handler in logging.root.handlers[:]:
        if isinstance(handler, logging.StreamHandler) and handler.formatter:
            fmt = handler.formatter._fmt or ""
            if "[%(request_id)s]" in fmt:
                return

    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s [%(request_id)s] %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    ))
    # Inject request_id into every LogRecord
    class RequestIDFilter(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            record.request_id = _request_id_var.get()
            return True

    handler.addFilter(RequestIDFilter())
    logging.root.addHandler(handler)
    logging.root.setLevel(logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)


SUPABASE_URL = None
SUPABASE_SERVICE_KEY = None
_admin_client = None


@dataclass
class AuthenticatedUser:
    user_id: str
    token: str


@asynccontextmanager
async def lifespan(app: FastAPI):
    global SUPABASE_URL, SUPABASE_SERVICE_KEY, _admin_client
    import os
    _configure_logging()
    SUPABASE_URL = os.getenv("SUPABASE_URL")
    SUPABASE_SERVICE_KEY = os.getenv("SUPABASE_SERVICE_KEY")
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        raise RuntimeError("SUPABASE_URL and SUPABASE_SERVICE_KEY must be set")
    _admin_client = create_client(SUPABASE_URL, SUPABASE_SERVICE_KEY)
    stale_minutes = int(os.getenv("TASK_STALE_MINUTES", "30"))
    sweep = create_memory_client(SUPABASE_URL, SUPABASE_SERVICE_KEY)
    reaped = sweep.reap_stale_tasks(stale_minutes)
    if reaped:
        logger.info("Startup: reaped %d stale running tasks (>%dm old)", reaped, stale_minutes)
    from embeddings import get_default_embed_model, get_expected_embedding_dimension
    _active_model = get_default_embed_model()
    _expected_dim = get_expected_embedding_dimension(_active_model)
    if _expected_dim:
        _stored_dim = sweep.get_stored_embedding_dimension()
        if _stored_dim and _stored_dim != _expected_dim:
            logger.warning(
                "Embedding dimension mismatch: stored=%d, model '%s' expects %d. "
                "Run POST /embed/batch?force=true to re-embed all memories.",
                _stored_dim, _active_model, _expected_dim,
            )
    yield


app = FastAPI(title="Memory Bridge API", version="2.0.0", lifespan=lifespan)


@app.middleware("http")
async def request_context_middleware(request: Request, call_next):
    """Set per-request correlation ID and expose in response header."""
    request_id = request.headers.get("X-Request-ID", str(uuid.uuid4()))
    request.state.request_id = request_id
    token = _request_id_var.set(request_id)
    try:
        response = await call_next(request)
    finally:
        _request_id_var.reset(token)
    response.headers["X-Request-ID"] = request_id
    return response


def get_supabase_admin() -> Client:
    """Service-role client for admin operations (login/signup, token validation).

    This client bypasses RLS and must only be used for operations that require
    service-level privileges, never for user-scoped data access.
    """
    return _admin_client


def create_user_client(user_id: str, user_token: str) -> MemoryClient:
    """Create a user-scoped MemoryClient authenticated with the user's JWT.

    The client uses the anon key + user's JWT so that RLS policies enforce
    user isolation. User-scoped data operations must always use this pattern,
    not the service-role client.
    """
    client = create_memory_client(SUPABASE_URL, SUPABASE_SERVICE_KEY, user_id)
    client.set_user_token(SUPABASE_URL, user_token)
    return client


def validate_vault_path(vault_path: str) -> str:
    """Resolve an Obsidian vault path and optionally constrain it to a sync root."""
    resolved_vault = Path(vault_path).expanduser().resolve(strict=False)
    sync_root = os.getenv("MEMORY_BRIDGE_SYNC_ROOT")

    if not sync_root:
        return str(resolved_vault)

    resolved_root = Path(sync_root).expanduser().resolve(strict=False)
    try:
        resolved_vault.relative_to(resolved_root)
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail="vault_path must be within MEMORY_BRIDGE_SYNC_ROOT",
        ) from exc

    return str(resolved_vault)


async def get_current_user(
    authorization: str = Header(None),
) -> AuthenticatedUser:
    """Dependency: validate Bearer token and return authenticated user context.

    Uses service-role client only for JWT validation, then passes the user's
    JWT to the data layer so RLS enforces isolation.

    Error responses:
    - Missing header         -> 401 "Missing authorization header"
    - Malformed header       -> 401 "Invalid authorization header format"
    - Invalid/expired token  -> 401 "Invalid token"
    - Auth service failure   -> 401 "Authentication failed"
    """
    if not authorization:
        raise HTTPException(status_code=401, detail="Missing authorization header")

    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Invalid authorization header format")

    token = authorization.replace("Bearer ", "")
    supabase = get_supabase_admin()

    try:
        user = supabase.auth.get_user(token)
    except Exception as e:
        logger.error("Auth service error: %s", e)
        raise HTTPException(status_code=401, detail="Authentication failed")

    if not user or not user.user:
        raise HTTPException(status_code=401, detail="Invalid token")

    return AuthenticatedUser(user_id=user.user.id, token=token)


# --- Request Models ---

class MemoryCreate(BaseModel):
    title: str
    content: str
    tags: List[str] = []
    source: Optional[str] = None
    collection_id: Optional[str] = None
    metadata: Optional[dict] = None


class MemoryUpdate(BaseModel):
    title: Optional[str] = None
    content: Optional[str] = None
    tags: Optional[List[str]] = None
    metadata: Optional[dict] = None


class CollectionCreate(BaseModel):
    name: str
    description: Optional[str] = None


class SearchRequest(BaseModel):
    query: str
    limit: int = 10


class SemanticSearchRequest(BaseModel):
    query: str
    model: Optional[str] = None
    limit: int = 5


class EmbedMemoryRequest(BaseModel):
    memory_id: str
    model: Optional[str] = None
    max_chunk_tokens: Optional[int] = 256
    chunk_overlap: Optional[int] = 32
    force: bool = False


class EmbedBatchRequest(BaseModel):
    memory_ids: Optional[List[str]] = None
    model: Optional[str] = None
    force: bool = False
    max_chunk_tokens: int = 256
    chunk_overlap: int = 32


class DerivedMemoryCreateRequest(BaseModel):
    parent_memory_id: str
    kind: str
    content: str
    title: Optional[str] = None
    model_name: Optional[str] = None
    agent_name: Optional[str] = None
    metadata: Optional[dict] = None


class LoginRequest(BaseModel):
    email: str
    password: str


class SignupRequest(BaseModel):
    email: str
    password: str


class RefreshRequest(BaseModel):
    refresh_token: str


class ImportRequest(BaseModel):
    memories: List[dict] = []
    collections: List[dict] = []
    force: bool = False


class TaskCreateRequest(BaseModel):
    agent_name: str
    task_type: str
    input_data: Optional[dict] = None
    priority: Optional[int] = 0


class TaskClaimRequest(BaseModel):
    agent_name: str
    task_type: Optional[str] = None


class TaskCompleteRequest(BaseModel):
    output: Optional[dict] = None
    error: Optional[str] = None


class ConflictResolveRequest(BaseModel):
    strategy: str
    resolved_content: Optional[str] = None


class ObsidianSyncRequest(BaseModel):
    vault_path: str
    force: bool = False


class NotionSyncRequest(BaseModel):
    notion_token: str
    database_id: str
    force: bool = False


# --- Auth Endpoints ---

@app.post("/auth/login")
async def login(request: LoginRequest) -> dict:
    try:
        supabase = get_supabase_admin()
    except Exception as e:
        logger.error("Login error (config): %s", e)
        raise HTTPException(status_code=503, detail="Service not configured")
    try:
        response = supabase.auth.sign_in_with_password(
            {"email": request.email, "password": request.password}
        )
        return {
            "access_token": response.session.access_token,
            "refresh_token": response.session.refresh_token,
            "user_id": response.user.id,
        }
    except Exception as e:
        logger.error("Login error: %s", e)
        raise HTTPException(status_code=401, detail="Invalid credentials")


@app.post("/auth/signup")
async def signup(request: SignupRequest) -> dict:
    try:
        supabase = get_supabase_admin()
    except Exception as e:
        logger.error("Signup error (config): %s", e)
        raise HTTPException(status_code=503, detail="Service not configured")
    try:
        response = supabase.auth.sign_up({"email": request.email, "password": request.password})
        return {
            "user_id": response.user.id if response.user else None,
            "message": "Check email for confirmation" if not response.session else "Account created",
        }
    except Exception as e:
        logger.error("Signup error: %s", e)
        raise HTTPException(status_code=400, detail="Signup failed")


@app.post("/auth/refresh")
async def refresh_token(request: RefreshRequest) -> dict:
    try:
        supabase = get_supabase_admin()
    except Exception as e:
        logger.error("Refresh error (config): %s", e)
        raise HTTPException(status_code=503, detail="Service not configured")
    try:
        response = supabase.auth.refresh_session(request.refresh_token)
        return {
            "access_token": response.session.access_token,
            "refresh_token": response.session.refresh_token,
            "user_id": response.user.id,
        }
    except Exception as e:
        logger.error("Token refresh error: %s", e)
        raise HTTPException(status_code=401, detail="Token refresh failed")


# --- Collections ---

@app.post("/collections")
async def create_collection(
    request: CollectionCreate, user: AuthenticatedUser = Depends(get_current_user)
) -> dict:
    client = create_user_client(user.user_id, user.token)
    return client.create_collection(request.name, request.description)


@app.get("/collections")
async def get_collections(user: AuthenticatedUser = Depends(get_current_user)) -> List[dict]:
    client = create_user_client(user.user_id, user.token)
    return client.get_collections()


@app.delete("/collections/{collection_id}")
async def delete_collection(
    collection_id: str, user: AuthenticatedUser = Depends(get_current_user)
) -> dict:
    client = create_user_client(user.user_id, user.token)
    client.delete_collection(collection_id)
    return {"status": "deleted"}


# --- Memories ---

@app.post("/memories")
async def create_memory(
    request: MemoryCreate, user: AuthenticatedUser = Depends(get_current_user)
) -> dict:
    client = create_user_client(user.user_id, user.token)
    return client.create_memory(
        title=request.title,
        content=request.content,
        tags=request.tags,
        source=request.source,
        collection_id=request.collection_id,
        metadata=request.metadata,
    )


@app.get("/memories")
async def get_memories(
    collection_id: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    status: Optional[str] = None,
    user: AuthenticatedUser = Depends(get_current_user),
) -> List[dict]:
    client = create_user_client(user.user_id, user.token)
    return client.get_memories(collection_id=collection_id, limit=limit, offset=offset, status=status)


@app.get("/memories/{memory_id}")
async def get_memory(memory_id: str, user: AuthenticatedUser = Depends(get_current_user)) -> dict:
    client = create_user_client(user.user_id, user.token)
    memory = client.get_memory(memory_id)
    if not memory:
        raise HTTPException(status_code=404, detail="Memory not found")
    return memory


@app.put("/memories/{memory_id}")
async def update_memory(
    memory_id: str,
    request: MemoryUpdate,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    client = create_user_client(user.user_id, user.token)
    memory = client.update_memory(
        memory_id,
        title=request.title,
        content=request.content,
        tags=request.tags,
        metadata=request.metadata,
    )
    if not memory:
        raise HTTPException(status_code=404, detail="Memory not found")
    return memory


@app.delete("/memories/{memory_id}")
async def delete_memory(
    memory_id: str,
    soft: bool = True,
    confirm: bool = False,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    if not soft and not confirm:
        raise HTTPException(
            status_code=400,
            detail="Hard delete requires confirm=true query parameter",
        )
    client = create_user_client(user.user_id, user.token)
    client.delete_memory(memory_id, soft=soft)
    return {"status": "deleted", "soft": soft}


# --- Search ---

@app.post("/search")
async def search_memories(
    request: SearchRequest, user: AuthenticatedUser = Depends(get_current_user)
) -> dict:
    client = create_user_client(user.user_id, user.token)
    results = client.search(request.query, request.limit)
    return {"query": request.query, "results": results, "count": len(results)}


@app.post("/search/semantic")
async def semantic_search_memories(
    request: SemanticSearchRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    _rl: None = Depends(_rate_limiter("RATE_LIMIT_SEARCH", 30, "search")),
) -> dict:
    from embeddings import semantic_search, get_default_embed_model
    model = request.model or get_default_embed_model()
    client = create_user_client(user.user_id, user.token)
    results = await semantic_search(client, request.query, limit=request.limit, model=model)
    return {"query": request.query, "results": results, "count": len(results)}


@app.post("/search/hybrid")
async def hybrid_search_memories(
    request: SemanticSearchRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    _rl: None = Depends(_rate_limiter("RATE_LIMIT_SEARCH", 30, "search")),
) -> dict:
    from embeddings import hybrid_search, get_default_embed_model
    model = request.model or get_default_embed_model()
    client = create_user_client(user.user_id, user.token)
    results = await hybrid_search(client, request.query, limit=request.limit, model=model)
    return {"query": request.query, "results": results, "count": len(results)}


# --- Embeddings ---

@app.post("/embed")
async def embed_memory(
    request: EmbedMemoryRequest,
    background_tasks: BackgroundTasks,
    user: AuthenticatedUser = Depends(get_current_user),
    _rl: None = Depends(_rate_limiter("RATE_LIMIT_EMBED", 10, "embed")),
) -> dict:
    from embeddings import get_default_embed_model
    model = request.model or get_default_embed_model()
    client = create_user_client(user.user_id, user.token)
    memory = client.get_memory(request.memory_id)
    if not memory:
        raise HTTPException(status_code=404, detail="Memory not found")

    async def run_embed():
        from embeddings import embed_memory_chunks
        c = create_user_client(user.user_id, user.token)
        count = await embed_memory_chunks(
            memory_client=c,
            memory_id=request.memory_id,
            title=memory["title"],
            content=memory["content"],
            model=model,
            max_tokens=request.max_chunk_tokens,
            overlap=request.chunk_overlap,
            force=request.force,
        )
        logger.info("Embedded %d chunks for memory %s", count, request.memory_id)

    background_tasks.add_task(run_embed)
    return {"status": "queued", "memory_id": request.memory_id, "model": model}


@app.post("/embed/batch")
async def embed_batch(
    request: EmbedBatchRequest,
    background_tasks: BackgroundTasks,
    user: AuthenticatedUser = Depends(get_current_user),
    _rl: None = Depends(_rate_limiter("RATE_LIMIT_EMBED_BATCH", 2, "embed_batch")),
) -> dict:
    from embeddings import get_default_embed_model
    model = request.model or get_default_embed_model()
    client = create_user_client(user.user_id, user.token)
    task = client.create_task(
        agent_name="bridge",
        task_type="embed_batch",
        input_data={"model": model, "force": request.force, "memory_ids": request.memory_ids},
    )
    task_id = task["id"]

    async def run_batch():
        from embeddings import embed_memory_chunks
        c = create_user_client(user.user_id, user.token)
        embedded = 0
        skipped = 0
        failed = 0
        try:
            if request.memory_ids:
                memories = [c.get_memory(mid) for mid in request.memory_ids]
                memories = [m for m in memories if m]
            else:
                memories = []
                page_size = 100
                offset = 0
                while True:
                    page = c.get_memories(limit=page_size, offset=offset, status="active")
                    if not page:
                        break
                    memories.extend(page)
                    if len(page) < page_size:
                        break
                    offset += page_size

            for memory in memories:
                try:
                    count = await embed_memory_chunks(
                        memory_client=c,
                        memory_id=memory["id"],
                        title=memory.get("title", ""),
                        content=memory.get("content", ""),
                        model=model,
                        max_tokens=request.max_chunk_tokens,
                        overlap=request.chunk_overlap,
                        force=request.force,
                    )
                    if count > 0:
                        embedded += 1
                    else:
                        skipped += 1
                except Exception as e:
                    logger.error("Failed to embed memory %s: %s", memory.get("id"), e)
                    failed += 1

            c.complete_task(task_id, output={
                "embedded": embedded,
                "skipped": skipped,
                "failed": failed,
                "total": len(memories),
            })
            logger.info("Batch embed done: %d embedded, %d skipped, %d failed", embedded, skipped, failed)
        except Exception as e:
            c.complete_task(task_id, error=str(e))
            logger.error("Batch embed failed: %s", e, exc_info=True)

    background_tasks.add_task(run_batch)
    return {"status": "queued", "task_id": task_id, "model": model}


# --- Derived Memories ---

@app.post("/derived-memories")
async def create_derived_memory(
    request: DerivedMemoryCreateRequest, user: AuthenticatedUser = Depends(get_current_user)
) -> dict:
    client = create_user_client(user.user_id, user.token)
    return client.create_derived_memory(
        parent_memory_id=request.parent_memory_id,
        kind=request.kind,
        content=request.content,
        title=request.title,
        model_name=request.model_name,
        agent_name=request.agent_name,
        metadata=request.metadata,
    )


@app.get("/derived-memories")
async def get_derived_memories(
    parent_memory_id: Optional[str] = None,
    kind: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    user: AuthenticatedUser = Depends(get_current_user),
) -> List[dict]:
    client = create_user_client(user.user_id, user.token)
    return client.get_derived_memories(
        parent_memory_id=parent_memory_id, kind=kind, limit=limit, offset=offset
    )


# --- Sync ---

@app.post("/sync/obsidian")
async def sync_obsidian(
    request: ObsidianSyncRequest,
    background_tasks: BackgroundTasks,
    user: AuthenticatedUser = Depends(get_current_user),
    _rl: None = Depends(_rate_limiter("RATE_LIMIT_SYNC", 5, "sync")),
) -> dict:
    resolved_vault_path = validate_vault_path(request.vault_path)
    client = create_user_client(user.user_id, user.token)
    task = client.create_task(
        agent_name="bridge",
        task_type="sync_obsidian",
        input_data={"vault_path": resolved_vault_path, "force": request.force},
    )
    task_id = task["id"]

    def run_sync():
        from obsidian_sync import create_obsidian_sync, SyncDirection
        c = create_user_client(user.user_id, user.token)
        try:
            sync = create_obsidian_sync(resolved_vault_path, c, SyncDirection.BIDIRECTIONAL)
            result = sync.sync_bidirectional(force=request.force)
            output = result if isinstance(result, dict) else {"result": str(result)}
            c.complete_task(task_id, output=output)
            logger.info("Obsidian sync complete: %s", result)
        except Exception as e:
            c.complete_task(task_id, error=str(e))
            logger.error("Obsidian sync failed: %s", e, exc_info=True)

    background_tasks.add_task(run_sync)
    return {"status": "queued", "vault_path": resolved_vault_path, "task_id": task_id}


@app.post("/sync/notion")
async def sync_notion(
    request: NotionSyncRequest,
    background_tasks: BackgroundTasks,
    user: AuthenticatedUser = Depends(get_current_user),
    _rl: None = Depends(_rate_limiter("RATE_LIMIT_SYNC", 5, "sync")),
) -> dict:
    client = create_user_client(user.user_id, user.token)
    task = client.create_task(
        agent_name="bridge",
        task_type="sync_notion",
        input_data={"database_id": request.database_id, "force": request.force},
    )
    task_id = task["id"]

    def run_sync():
        from notion_sync import create_notion_sync, SyncDirection
        from notion_client import Client as NotionClient
        notion = NotionClient(auth=request.notion_token)
        notion.database_id = request.database_id
        c = create_user_client(user.user_id, user.token)
        try:
            sync = create_notion_sync(notion, c, SyncDirection.BIDIRECTIONAL)
            result = sync.sync_bidirectional(force=request.force)
            output = result if isinstance(result, dict) else {"result": str(result)}
            c.complete_task(task_id, output=output)
            logger.info("Notion sync complete: %s", result)
        except Exception as e:
            c.complete_task(task_id, error=str(e))
            logger.error("Notion sync failed: %s", e, exc_info=True)

    background_tasks.add_task(run_sync)
    return {"status": "queued", "database_id": request.database_id, "task_id": task_id}


@app.post("/webhooks/notion")
async def notion_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
):
    """Receive and process Notion webhook events.

    Requires X-Notion-Signature header with valid HMAC-SHA256 signature.
    Set NOTION_WEBHOOK_SECRET env var to enable verification.
    """
    import json
    secret = os.getenv("NOTION_WEBHOOK_SECRET", "")
    raw_body = await request.body()

    if secret:
        sig = request.headers.get("X-Notion-Signature", "")
        if not sig:
            raise HTTPException(status_code=401, detail="Missing X-Notion-Signature")
        from webhooks import create_notion_webhook_handler
        handler = create_notion_webhook_handler(None)
        if not handler.verify_signature(raw_body, sig, secret):
            raise HTTPException(status_code=401, detail="Invalid signature")

    event = json.loads(raw_body.decode())
    background_tasks.add_task(_dispatch_notion_event, event)
    return {"status": "received"}


def _get_event_page_id(event: dict) -> Optional[str]:
    entity = event.get("entity", {})
    if entity.get("type") == "page":
        return entity.get("id")
    data = event.get("data", {})
    if data.get("id"):
        return data["id"]
    return event.get("page", {}).get("id")


def _dispatch_notion_event(event: dict):
    """Process a Notion webhook event in the background using service-role access."""
    from webhooks import create_notion_webhook_handler
    try:
        page_id = _get_event_page_id(event)
        user_id = None
        if page_id:
            admin = get_supabase_admin()
            result = (
                admin.table("sync_links")
                .select("user_id")
                .eq("provider", "notion")
                .eq("external_id", page_id)
                .limit(1)
                .execute()
            )
            if result.data:
                user_id = result.data[0]["user_id"]

        if not user_id:
            logger.warning("Cannot determine user for Notion event page_id=%s; skipping", page_id)
            return

        client = create_memory_client(SUPABASE_URL, SUPABASE_SERVICE_KEY, user_id=user_id)
        handler = create_notion_webhook_handler(client)
        handler.handle_event(event)
    except Exception:
        logger.exception("Failed to process Notion webhook event")


async def _llm_resolve_conflict(conflict: dict) -> str:
    """Call Claude to merge two conflicting memory versions into one."""
    try:
        import anthropic
    except ImportError:
        raise RuntimeError("anthropic package not installed; run: pip install 'memory-bridge[llm]'")

    ac = anthropic.AsyncAnthropic()
    message = await ac.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=4096,
        system=[{
            "type": "text",
            "text": (
                "You are a merge conflict resolver for a personal memory management system. "
                "Merge two conflicting versions of a note into one coherent version that preserves "
                "all unique, non-redundant information from both. "
                "Return only the merged content — no preamble, explanation, or metadata."
            ),
            "cache_control": {"type": "ephemeral"},
        }],
        messages=[{
            "role": "user",
            "content": (
                f"Merge these two conflicting versions:\n\n"
                f"**Version A** (from {conflict.get('provider_a', 'unknown')}):\n"
                f"Title: {conflict.get('title_a', '')}\n"
                f"{conflict.get('content_a', '')}\n\n"
                f"**Version B** (from {conflict.get('provider_b', 'unknown')}):\n"
                f"Title: {conflict.get('title_b', '')}\n"
                f"{conflict.get('content_b', '')}"
            ),
        }],
    )
    return message.content[0].text


# --- Conflicts ---

@app.get("/conflicts")
async def get_conflicts(
    status: Optional[str] = None, user: AuthenticatedUser = Depends(get_current_user)
) -> List[dict]:
    client = create_user_client(user.user_id, user.token)
    return client.get_conflicts(status=status)


@app.get("/conflicts/{conflict_id}")
async def get_conflict(
    conflict_id: str, user: AuthenticatedUser = Depends(get_current_user)
) -> dict:
    client = create_user_client(user.user_id, user.token)
    conflict = client.get_conflict(conflict_id)
    if not conflict:
        raise HTTPException(status_code=404, detail="Conflict not found")
    return conflict


@app.post("/conflicts/{conflict_id}/resolve")
async def resolve_conflict(
    conflict_id: str,
    request: ConflictResolveRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    client = create_user_client(user.user_id, user.token)
    conflict = client.get_conflict(conflict_id)
    if not conflict:
        raise HTTPException(status_code=404, detail="Conflict not found")

    resolved_content = request.resolved_content

    if request.strategy == "llm_suggested":
        if not os.getenv("ANTHROPIC_API_KEY"):
            raise HTTPException(
                status_code=503,
                detail="LLM resolution unavailable: ANTHROPIC_API_KEY not configured",
            )
        try:
            resolved_content = await _llm_resolve_conflict(conflict)
        except Exception as e:
            logger.error("LLM conflict resolution failed: %s", e)
            raise HTTPException(status_code=502, detail="LLM resolution failed")

    result = client.resolve_conflict(
        conflict_id, strategy=request.strategy, resolved_content=resolved_content
    )
    if not result:
        raise HTTPException(status_code=404, detail="Conflict not found")
    return result


# --- Agent Tasks ---

@app.get("/tasks/pending")
async def get_pending_tasks(
    agent_name: Optional[str] = None,
    task_type: Optional[str] = None,
    limit: int = 10,
    user: AuthenticatedUser = Depends(get_current_user),
) -> List[dict]:
    client = create_user_client(user.user_id, user.token)
    return client.get_pending_tasks(agent_name=agent_name, task_type=task_type, limit=limit)


@app.post("/tasks")
async def create_task(
    request: TaskCreateRequest, user: AuthenticatedUser = Depends(get_current_user)
) -> dict:
    client = create_user_client(user.user_id, user.token)
    return client.create_task(
        agent_name=request.agent_name,
        task_type=request.task_type,
        input_data=request.input_data,
        priority=request.priority,
    )


@app.get("/tasks")
async def get_tasks(
    agent_name: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    user: AuthenticatedUser = Depends(get_current_user),
) -> List[dict]:
    client = create_user_client(user.user_id, user.token)
    return client.get_tasks(agent_name=agent_name, status=status, limit=limit, offset=offset)


@app.get("/tasks/stats")
async def get_task_stats(user: AuthenticatedUser = Depends(get_current_user)) -> dict:
    client = create_user_client(user.user_id, user.token)
    return client.get_task_stats()


@app.get("/tasks/{task_id}")
async def get_task(task_id: str, user: AuthenticatedUser = Depends(get_current_user)) -> dict:
    client = create_user_client(user.user_id, user.token)
    task = client.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


@app.post("/tasks/claim")
async def claim_task(
    request: TaskClaimRequest, user: AuthenticatedUser = Depends(get_current_user)
) -> dict:
    client = create_user_client(user.user_id, user.token)
    task = client.claim_task(agent_name=request.agent_name, task_type=request.task_type)
    if not task:
        raise HTTPException(status_code=404, detail="No pending tasks available")
    return {
        "task_id": task.task_id,
        "agent_name": task.agent_name,
        "task_type": task.task_type,
        "input_data": task.input_data,
    }


@app.post("/tasks/{task_id}/complete")
async def complete_task(
    task_id: str,
    request: TaskCompleteRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    client = create_user_client(user.user_id, user.token)
    success = client.complete_task(task_id, output=request.output, error=request.error)
    if not success:
        raise HTTPException(status_code=500, detail="Failed to complete task")
    return {"status": "completed", "task_id": task_id}


# --- Events ---

@app.get("/events")
async def get_events(
    memory_id: Optional[str] = None,
    limit: int = 50,
    user: AuthenticatedUser = Depends(get_current_user),
) -> List[dict]:
    client = create_user_client(user.user_id, user.token)
    return client.get_events(memory_id=memory_id, limit=limit)


@app.get("/stats")
async def get_stats(user: AuthenticatedUser = Depends(get_current_user)) -> dict:
    client = create_user_client(user.user_id, user.token)
    return client.get_stats()


# --- Export / Import ---

@app.get("/export")
async def export_data(user: AuthenticatedUser = Depends(get_current_user)) -> dict:
    from datetime import datetime, timezone
    client = create_user_client(user.user_id, user.token)

    memories: List[dict] = []
    page_size = 100
    offset = 0
    while True:
        page = client.get_memories(limit=page_size, offset=offset)
        if not page:
            break
        memories.extend(page)
        if len(page) < page_size:
            break
        offset += page_size

    return {
        "version": "1.0",
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "memories": memories,
        "collections": client.get_collections(),
    }


@app.post("/import")
async def import_data(
    request: ImportRequest,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    client = create_user_client(user.user_id, user.token)
    created_cols = 0
    col_id_map: dict = {}

    existing_cols = {c["name"]: c["id"] for c in client.get_collections()}
    for col in request.collections:
        name = col.get("name", "").strip()
        if not name:
            continue
        if name in existing_cols:
            col_id_map[col.get("id", "")] = existing_cols[name]
        else:
            new_col = client.create_collection(name, col.get("description"))
            existing_cols[name] = new_col["id"]
            col_id_map[col.get("id", "")] = new_col["id"]
            created_cols += 1

    created = 0
    skipped = 0
    failed = 0
    for mem in request.memories:
        content_hash = mem.get("content_hash")
        if content_hash and not request.force:
            if client.get_memory_by_content_hash(content_hash):
                skipped += 1
                continue
        try:
            col_id = mem.get("collection_id")
            if col_id:
                col_id = col_id_map.get(col_id, col_id)
            client.create_memory(
                title=mem.get("title", "Untitled"),
                content=mem.get("content", ""),
                tags=mem.get("tags", []),
                source=mem.get("source"),
                collection_id=col_id,
                metadata=mem.get("metadata"),
            )
            created += 1
        except Exception as e:
            logger.error("Import failed for memory %s: %s", mem.get("id"), e)
            failed += 1

    return {
        "collections_created": created_cols,
        "memories_created": created,
        "memories_skipped": skipped,
        "memories_failed": failed,
    }


# --- Health ---

@app.get("/health")
async def health() -> dict:
    """Basic liveness check. For detailed health use /health/detailed."""
    return {"status": "healthy", "version": "2.0.0"}


@app.get("/health/detailed")
async def health_detailed() -> dict:
    """Readiness check that verifies Supabase connectivity.

    Returns 503 when database is unreachable so load balancers can detect
    downstream failures and stop routing traffic here.
    """
    try:
        supabase = get_supabase_admin()
        supabase.table("profiles").select("id").limit(1).execute()
    except Exception as e:
        logger.warning("Health check failed: %s", e)
        raise HTTPException(
            status_code=503,
            detail={"status": "unhealthy", "database": "disconnected"},
        )
    from embeddings import get_default_embed_model, get_expected_embedding_dimension
    active_model = get_default_embed_model()
    expected_dim = get_expected_embedding_dimension(active_model)
    embedding_status = "ok"
    if expected_dim:
        admin = create_memory_client(SUPABASE_URL, SUPABASE_SERVICE_KEY)
        stored_dim = admin.get_stored_embedding_dimension()
        if stored_dim and stored_dim != expected_dim:
            embedding_status = (
                f"dimension_mismatch: stored={stored_dim}, "
                f"model '{active_model}' expects {expected_dim}"
            )
    return {
        "status": "healthy",
        "version": "2.0.0",
        "database": "connected",
        "embedding_model": active_model,
        "embedding_status": embedding_status,
    }


def main() -> None:
    """Entrypoint for the memory-bridge-api console script."""
    import uvicorn

    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8003"))
    uvicorn.run("api:app", host=host, port=port)
