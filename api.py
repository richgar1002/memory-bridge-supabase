"""
Memory Bridge API - Production REST API
FastAPI server with JWT auth, background tasks, agent task queue, conflict resolution.
"""

import os
import uuid
import logging
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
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


@dataclass
class AuthenticatedUser:
    user_id: str
    token: str


@asynccontextmanager
async def lifespan(app: FastAPI):
    global SUPABASE_URL, SUPABASE_SERVICE_KEY
    import os
    _configure_logging()
    SUPABASE_URL = os.getenv("SUPABASE_URL")
    SUPABASE_SERVICE_KEY = os.getenv("SUPABASE_SERVICE_KEY")
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        raise RuntimeError("SUPABASE_URL and SUPABASE_SERVICE_KEY must be set")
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
    return create_client(SUPABASE_URL, SUPABASE_SERVICE_KEY)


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
    model: Optional[str] = "nomic-embed-text"
    limit: int = 5


class EmbedMemoryRequest(BaseModel):
    memory_id: str
    model: Optional[str] = "nomic-embed-text"
    max_chunk_tokens: Optional[int] = 256
    chunk_overlap: Optional[int] = 32
    force: bool = False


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
        raise HTTPException(status_code=400, detail=str(e))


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
    status: Optional[str] = None,
    user: AuthenticatedUser = Depends(get_current_user),
) -> List[dict]:
    client = create_user_client(user.user_id, user.token)
    return client.get_memories(collection_id=collection_id, limit=limit, status=status)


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
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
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
    request: SemanticSearchRequest, user: AuthenticatedUser = Depends(get_current_user)
) -> dict:
    from embeddings import semantic_search
    client = create_user_client(user.user_id, user.token)
    results = semantic_search(client, request.query, limit=request.limit, model=request.model)
    return {"query": request.query, "results": results, "count": len(results)}


@app.post("/search/hybrid")
async def hybrid_search_memories(
    request: SemanticSearchRequest, user: AuthenticatedUser = Depends(get_current_user)
) -> dict:
    from embeddings import hybrid_search
    client = create_user_client(user.user_id, user.token)
    results = hybrid_search(client, request.query, limit=request.limit, model=request.model)
    return {"query": request.query, "results": results, "count": len(results)}


# --- Embeddings ---

@app.post("/embed")
async def embed_memory(
    request: EmbedMemoryRequest,
    background_tasks: BackgroundTasks,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    client = create_user_client(user.user_id, user.token)
    memory = client.get_memory(request.memory_id)
    if not memory:
        raise HTTPException(status_code=404, detail="Memory not found")

    def run_embed():
        from embeddings import embed_memory_chunks
        c = create_user_client(user.user_id, user.token)
        count = embed_memory_chunks(
            memory_client=c,
            memory_id=request.memory_id,
            title=memory["title"],
            content=memory["content"],
            model=request.model,
            max_tokens=request.max_chunk_tokens,
            overlap=request.chunk_overlap,
            force=request.force,
        )
        logger.info("Embedded %d chunks for memory %s", count, request.memory_id)

    background_tasks.add_task(run_embed)
    return {"status": "queued", "memory_id": request.memory_id, "model": request.model}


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
    user: AuthenticatedUser = Depends(get_current_user),
) -> List[dict]:
    client = create_user_client(user.user_id, user.token)
    return client.get_derived_memories(
        parent_memory_id=parent_memory_id, kind=kind, limit=limit
    )


# --- Sync ---

@app.post("/sync/obsidian")
async def sync_obsidian(
    request: ObsidianSyncRequest,
    background_tasks: BackgroundTasks,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    resolved_vault_path = validate_vault_path(request.vault_path)

    def run_sync():
        from obsidian_sync import create_obsidian_sync, SyncDirection
        client = create_user_client(user.user_id, user.token)
        sync = create_obsidian_sync(resolved_vault_path, client, SyncDirection.BIDIRECTIONAL)
        result = sync.sync_bidirectional(force=request.force)
        logger.info("Obsidian sync complete: %s", result)

    background_tasks.add_task(run_sync)
    return {"status": "queued", "vault_path": resolved_vault_path}


@app.post("/sync/notion")
async def sync_notion(
    request: NotionSyncRequest,
    background_tasks: BackgroundTasks,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    def run_sync():
        from notion_sync import create_notion_sync, SyncDirection
        from notion_client import Client as NotionClient
        notion = NotionClient(auth=request.notion_token)
        notion.database_id = request.database_id
        client = create_user_client(user.user_id, user.token)
        sync = create_notion_sync(notion, client, SyncDirection.BIDIRECTIONAL)
        result = sync.sync_bidirectional(force=request.force)
        logger.info("Notion sync complete: %s", result)

    background_tasks.add_task(run_sync)
    return {"status": "queued", "database_id": request.database_id}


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


def _dispatch_notion_event(event: dict):
    """Process a Notion webhook event in the background using service-role access."""
    from webhooks import create_notion_webhook_handler
    try:
        client = create_memory_client(SUPABASE_URL, SUPABASE_SERVICE_KEY)
        handler = create_notion_webhook_handler(client)
        handler.handle_event(event)
    except Exception:
        logger.exception("Failed to process Notion webhook event")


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
    result = client.resolve_conflict(
        conflict_id, strategy=request.strategy, resolved_content=request.resolved_content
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
    user: AuthenticatedUser = Depends(get_current_user),
) -> List[dict]:
    client = create_user_client(user.user_id, user.token)
    return client.get_tasks(agent_name=agent_name, status=status, limit=limit)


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
        return {"status": "healthy", "version": "2.0.0", "database": "connected"}
    except Exception as e:
        logger.warning("Health check failed: %s", e)
        raise HTTPException(
            status_code=503,
            detail={"status": "unhealthy", "database": "disconnected"},
        )


def main() -> None:
    """Entrypoint for the memory-bridge-api console script."""
    import uvicorn

    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8003"))
    uvicorn.run("api:app", host=host, port=port)
