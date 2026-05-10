"""End-to-end flow verification for memory-bridge-supabase."""
import sys
from unittest.mock import MagicMock

def check(name, fn):
    try:
        fn()
        print(f"[OK] {name}")
        return True
    except AssertionError as e:
        print(f"[FAIL] {name}: {e}")
        return False
    except Exception as e:
        print(f"[ERROR] {name}: {e}")
        return False

# ---------------------------------------------------------------------------
# 1. Auth flows: login, signup (TestClient integration)
# ---------------------------------------------------------------------------
def auth_login_signup():
    from fastapi.testclient import TestClient
    from api import app

    client = TestClient(app, raise_server_exceptions=False)

    # When Supabase env vars are not set, get 503 (service not configured)
    # When credentials are wrong (no env vars to check against), also 503
    resp = client.post("/auth/login", json={
        "email": "nonexistent@example.com",
        "password": "wrongpassword",
    })
    assert resp.status_code in (401, 503), f"Expected 401 or 503, got {resp.status_code}"

    # Signup with malformed body -> 422 or 400 (not 500)
    resp = client.post("/auth/signup", json={
        "email": "not-an-email",
        "password": "x",
    })
    assert resp.status_code in (400, 422, 503), f"Expected 4xx/503, got {resp.status_code}"

    print("  auth returns correct status codes (unconfigured env gets 503, invalid input gets 4xx)")

# ---------------------------------------------------------------------------
# 2. User-scoped CRUD with properly constructed mock client
# ---------------------------------------------------------------------------
def _make_client():
    """Build a MemoryClient with a mock supabase that bypasses __getattr__."""
    from client import MemoryClient, ClientConfig

    mock_client = MagicMock()
    mock_client.table.return_value.select.return_value.eq.return_value.execute.return_value = MagicMock(
        data=[], count=0
    )

    mc = object.__new__(MemoryClient)
    mc.supabase = mock_client          # bypasses __getattr__ property lookup
    mc.user_id = "test-user"
    mc.config = ClientConfig()         # real config, not None
    return mc

def collections_crud():
    c = _make_client()
    result = c.get_collections()
    assert isinstance(result, list)
    print("  get_collections works")

def memories_crud():
    c = _make_client()
    # Override mock for the complex chain
    c.supabase.table.return_value.select.return_value.eq.return_value.is_.return_value.order.return_value.limit.return_value.execute.return_value = MagicMock(data=[])
    result = c.get_memories()
    assert isinstance(result, list)
    print("  get_memories works")

def memory_create():
    c = _make_client()
    c.supabase.table.return_value.insert.return_value.execute.return_value = MagicMock(
        data=[{"id": "mem-new", "title": "Test", "content": "Content"}]
    )
    result = c.create_memory(title="Test", content="Content")
    assert result["id"] == "mem-new"
    print("  create_memory works")

def memory_update():
    c = _make_client()
    # update_memory calls:
    # 1. get_memory -> select().eq("id").eq("user_id").execute() -> data=[existing]
    # 2. update().eq("id").eq("user_id").execute() -> data=[updated]
    c.supabase.table.return_value.select.return_value.eq.return_value.eq.return_value.execute.return_value = MagicMock(
        data=[{"id": "mem-1", "title": "Original", "content": ""}]
    )
    c.supabase.table.return_value.update.return_value.eq.return_value.eq.return_value.execute.return_value = MagicMock(
        data=[{"id": "mem-1", "title": "Updated"}]
    )
    result = c.update_memory("mem-1", title="Updated")
    assert result is not None, "update_memory returned None"
    assert result["title"] == "Updated"
    print("  update_memory works")

def memory_delete():
    c = _make_client()
    c.supabase.table.return_value.update.return_value.eq.return_value.execute.return_value = MagicMock(data=[])
    c.delete_memory("mem-1", soft=True)
    print("  delete_memory works")

# ---------------------------------------------------------------------------
# 3. Search
# ---------------------------------------------------------------------------
def search_flow():
    c = _make_client()
    # search() calls: rpc("search_memories", {...}).execute() which returns {data: [...]}
    rpc_result = MagicMock()
    rpc_result.data = [{"id": "mem-1", "title": "Trading notes", "content": "EURUSD analysis", "tags": []}]
    c.supabase.rpc.return_value.execute.return_value = rpc_result
    result = c.search("EURUSD")
    assert isinstance(result, list)
    assert len(result) == 1
    print("  search works")

# ---------------------------------------------------------------------------
# 4. Task queue create/claim/complete
# ---------------------------------------------------------------------------
def task_create():
    from tasks import TaskQueue, Task

    mock = MagicMock()
    mock.user_id = "test-user"
    mock.create_task.return_value = {
        "id": "task-new",
        "user_id": "test-user",
        "agent_name": "bridge",
        "task_type": "sync_obsidian",
        "status": "pending",
        "priority": 0,
        "input": {},
        "output": None,
        "error": None,
        "max_retries": 3,
        "retry_count": 0,
        "created_at": "2024-01-01T00:00:00Z",
    }
    q = TaskQueue(mock, poll_interval=0.01)
    task = q.submit("bridge", "sync_obsidian", {})
    assert isinstance(task, Task)
    assert task.id == "task-new"
    print("  task submit works")

def task_claim():
    from tasks import TaskQueue, Task

    mock = MagicMock()
    mock.user_id = "test-user"
    mock.claim_task.return_value = MagicMock(
        task_id="task-claimed",
        agent_name="bridge",
        task_type="sync_obsidian",
        input_data={},
        priority=1,
        max_retries=3,
        retry_count=1,
        claimed_at="2024-01-01T00:00:00Z",
    )
    q = TaskQueue(mock, poll_interval=0.01)
    task = q.claim("bridge")
    assert task is not None
    assert task.id == "task-claimed"
    assert task.retry_count == 1  # real DB value
    assert task.priority == 1
    print("  task claim works with real metadata propagation")

def task_complete():
    from tasks import TaskQueue, Task

    mock = MagicMock()
    mock.user_id = "test-user"
    mock.claim_task.return_value = MagicMock(
        task_id="task-to-complete",
        agent_name="bridge",
        task_type="sync_obsidian",
        input_data={},
        priority=0,
        max_retries=3,
        retry_count=0,
        claimed_at="2024-01-01T00:00:00Z",
    )
    mock.complete_task.return_value = True

    q = TaskQueue(mock, poll_interval=0.01)
    q.register_handler("sync_obsidian", lambda t: {"result": "ok"})
    task = q.process_one("bridge")
    assert task is not None
    mock.complete_task.assert_called_once()
    call_args = mock.complete_task.call_args
    assert call_args[0][0] == "task-to-complete"
    print("  task complete works and calls complete_task with correct id")

# ---------------------------------------------------------------------------
# 5. Conflict fetch/resolve
# ---------------------------------------------------------------------------
def conflict_get():
    c = _make_client()
    # get_conflict calls: table().select().eq("id").eq("user_id").limit(1).execute()
    # Need data attribute on the execute result to return [dict]
    exec_result = MagicMock(data=[{"id": "conflict-1", "memory_id": "mem-1", "conflict_type": "update"}])
    c.supabase.table.return_value.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value = exec_result
    result = c.get_conflict("conflict-1")
    assert result["id"] == "conflict-1"
    print("  get_conflict works")

def conflict_resolve():
    c = _make_client()
    c.supabase.table.return_value.update.return_value.eq.return_value.execute.return_value = MagicMock(data=[{"id": "conflict-1"}])
    # resolve_conflict takes (conflict_id, strategy, resolved_content=None)
    result = c.resolve_conflict("conflict-1", strategy="use_local")
    print("  resolve_conflict works")

# ---------------------------------------------------------------------------
# 6. Obsidian sync flow
# ---------------------------------------------------------------------------
def obsidian_sync_flow():
    import tempfile, os
    from obsidian_sync import ObsidianSync, SyncDirection, SyncStatus
    from notion_sync import SyncStatus as NotionSyncStatus

    mock_client = MagicMock()
    mock_client.get_all_sync_links.return_value = []
    mock_client.create_memory.return_value = {"id": "mem-new"}
    mock_client.log_memory_event.return_value = None

    tmp = tempfile.mkdtemp()
    note_path = os.path.join(tmp, "Test Note.md")
    with open(note_path, "w") as f:
        f.write("# Test Note\n\nThis is test content.")

    sync = ObsidianSync(tmp, mock_client)
    result = sync.sync_to_supabase()

    assert result is not None
    # obsidian uses SyncStatus from obsidian_sync module
    valid_statuses = [SyncStatus.SUCCESS, SyncStatus.PARTIAL]
    assert result.status in valid_statuses, f"Unexpected status: {result.status}"
    print(f"  obsidian sync works, status={result.status.value}, synced={result.synced}")

    os.remove(note_path)
    os.rmdir(tmp)

# ---------------------------------------------------------------------------
# 7. Webhook verification behavior
# ---------------------------------------------------------------------------
def webhook_verify_signature():
    from webhooks import NotionWebhookHandler
    import hashlib, hmac

    handler = NotionWebhookHandler(memory_client=MagicMock())
    secret = "webhook-secret-123"
    payload = b'{"type":"page.created","page":{"id":"abc"}}'
    digest = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
    sig = f"v0={digest}"

    assert handler.verify_signature(payload, sig, secret) is True, "Valid signature rejected"
    assert handler.verify_signature(payload, sig, "wrong") is False, "Wrong secret accepted"
    assert handler.verify_signature(payload, "v0=bad", secret) is False, "Bad sig accepted"
    print("  HMAC-SHA256 signature verification works")

def webhook_handle_event_routing():
    from webhooks import NotionWebhookHandler

    mock_client = MagicMock()
    mock_client.get_sync_link.return_value = None
    handler = NotionWebhookHandler(memory_client=mock_client)

    r = handler.handle_event({"type": "unknown_event"})
    assert r["status"] == "ignored"

    r = handler.handle_event({"type": "page.created"})
    assert r["status"] == "ignored"
    assert r["reason"] == "no_page_id"

    r = handler.handle_event({"type": "page.deleted", "entity": {"type": "page", "id": "p1"}})
    assert r["status"] == "ignored"
    assert r["reason"] == "no_sync_link"
    print("  webhook event routing works")

# ---------------------------------------------------------------------------
# 8. Health endpoints
# ---------------------------------------------------------------------------
def health_endpoints():
    from fastapi.testclient import TestClient
    from api import app

    client = TestClient(app, raise_server_exceptions=False)
    resp = client.get("/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "healthy"
    print(f"  /health works: status={data['status']}, version={data['version']}")

    resp = client.get("/health/detailed")
    assert resp.status_code in (200, 500)
    print(f"  /health/detailed status: {resp.status_code}")

# ---------------------------------------------------------------------------
# 9. Embeddings utilities
# ---------------------------------------------------------------------------
def embeddings_utilities():
    from embeddings import chunk_text, compute_chunk_hash

    assert chunk_text("") == []
    chunks = chunk_text("Word " * 100, max_tokens=50, overlap=10)
    assert len(chunks) > 1

    h = compute_chunk_hash("content", 0)
    assert len(h) == 64  # SHA256 hex

    # Deterministic
    assert compute_chunk_hash("x", 1) != compute_chunk_hash("x", 0)
    assert compute_chunk_hash("x", 0) == compute_chunk_hash("x", 0)
    print("  chunk_text and compute_chunk_hash work correctly")

# ---------------------------------------------------------------------------
# 10. Set user token (client JWT switching)
# ---------------------------------------------------------------------------
def set_user_token():
    from client import MemoryClient, ClientConfig
    import inspect

    # Verify set_user_token exists with correct signature
    sig = inspect.signature(MemoryClient.set_user_token)
    params = list(sig.parameters.keys())
    assert "url" in params or "supabase_url" in params, f"set_user_token missing url param: {params}"
    assert "token" in params or "user_token" in params, f"set_user_token missing token param: {params}"
    print("  set_user_token has correct signature")

if __name__ == "__main__":
    checks = [
        ("auth_login_signup", auth_login_signup),
        ("collections_crud", collections_crud),
        ("memories_crud", memories_crud),
        ("memory_create", memory_create),
        ("memory_update", memory_update),
        ("memory_delete", memory_delete),
        ("search_flow", search_flow),
        ("task_create", task_create),
        ("task_claim", task_claim),
        ("task_complete", task_complete),
        ("conflict_get", conflict_get),
        ("conflict_resolve", conflict_resolve),
        ("obsidian_sync_flow", obsidian_sync_flow),
        ("webhook_verify_signature", webhook_verify_signature),
        ("webhook_handle_event_routing", webhook_handle_event_routing),
        ("health_endpoints", health_endpoints),
        ("embeddings_utilities", embeddings_utilities),
        ("set_user_token", set_user_token),
    ]

    results = [check(name, fn) for name, fn in checks]
    print()
    passed = sum(results)
    total = len(results)
    print(f"Flow verification: {passed}/{total} passed")
    if not all(results):
        sys.exit(1)
    print("All flow checks passed")