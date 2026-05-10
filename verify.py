"""Verification script for memory-bridge-supabase."""
import sys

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

def logging_idempotent():
    import logging
    from api import _configure_logging
    _configure_logging()
    h1 = len(logging.root.handlers[:])
    _configure_logging()
    h2 = len(logging.root.handlers[:])
    assert h1 == h2, f"Handler count changed: {h1} -> {h2}"

def request_id_contextvar():
    from api import get_request_id, _request_id_var
    ctx = _request_id_var.set("test-req-456")
    try:
        rid = get_request_id()
        assert rid == "test-req-456", f"Expected test-req-456, got {rid}"
    finally:
        _request_id_var.reset(ctx)

def memory_client_methods():
    from client import MemoryClient
    methods = ["get_collections", "get_memories", "create_memory", "update_memory",
               "delete_memory", "search", "get_sync_link", "get_all_sync_links",
               "create_task", "claim_task", "complete_task", "get_conflict",
               "resolve_conflict", "set_user_token", "compute_content_hash"]
    client_methods = [m for m in dir(MemoryClient) if not m.startswith("_")]
    missing = [m for m in methods if m not in client_methods]
    assert not missing, f"Missing methods: {missing}"

def sync_result_deleted():
    from obsidian_sync import SyncResult as ObsSyncResult
    from notion_sync import SyncResult as NotionSyncResult
    for cls, name in [(ObsSyncResult, "obsidian"), (NotionSyncResult, "notion")]:
        fields = list(cls.__dataclass_fields__.keys())
        assert "deleted" in fields, f"{name}.SyncResult missing deleted. Fields: {fields}"

def webhook_methods():
    from webhooks import NotionWebhookHandler
    for meth in ["verify_signature", "handle_event", "handle_batch", "_extract_page_id"]:
        assert hasattr(NotionWebhookHandler, meth), f"Missing: {meth}"

def embeddings_utilities():
    from embeddings import chunk_text, compute_chunk_hash
    assert chunk_text("") == [], "empty text chunk"
    assert chunk_text("short") == ["short"], "short text chunk"
    assert compute_chunk_hash("x", 0) == compute_chunk_hash("x", 0), "deterministic"
    assert compute_chunk_hash("x", 0) != compute_chunk_hash("x", 1), "index changes hash"

def task_structure():
    from tasks import Task
    # Task has id/retry_count/max_retries/priority as dataclass fields
    import dataclasses
    assert dataclasses.is_dataclass(Task), "Task is not a dataclass"
    fields = list(Task.__annotations__.keys())
    for f in ["id", "status", "retry_count", "max_retries", "priority"]:
        assert f in fields, f"Task missing field: {f}. Have: {fields}"

def obsidian_sync_vault():
    """Verify ObsidianSync can be instantiated and has expected methods."""
    import tempfile, os
    from obsidian_sync import ObsidianSync
    tmp = tempfile.mkdtemp()
    sync = ObsidianSync(tmp, MagicMock())
    assert hasattr(sync, "sync_to_supabase"), "Missing sync_to_supabase"
    assert hasattr(sync, "sync_from_supabase"), "Missing sync_from_supabase"
    os.rmdir(tmp)

def notion_sync_import():
    from notion_sync import NotionSync, SyncResult
    assert hasattr(NotionSync, "sync_bidirectional"), "Missing sync_bidirectional"
    assert hasattr(NotionSync, "sync_from_supabase"), "Missing sync_from_supabase"
    assert hasattr(NotionSync, "sync_to_supabase"), "Missing sync_to_supabase"
    fields = list(SyncResult.__dataclass_fields__.keys())
    assert "deleted" in fields, "notion SyncResult missing deleted"

def api_endpoints():
    from api import app
    paths = sorted(set(r.path for r in app.routes))
    # Check critical endpoints are present
    expected = ["/auth/login", "/auth/signup", "/collections", "/memories",
                "/search", "/sync/obsidian", "/sync/notion", "/tasks",
                "/conflicts", "/health"]
    for ep in expected:
        assert any(ep == p for p in paths), f"Missing endpoint: {ep} among {paths}"

def tasks_module():
    from tasks import TaskQueue, Task, TaskStatus
    # Verify Task dataclass construction and field access
    t = Task(id="verify-check", user_id="u", agent_name="a", task_type="t",
             status="pending", priority=0, input_data={}, output=None,
             error=None, max_retries=3, retry_count=0,
             created_at="", started_at=None, completed_at=None)
    assert t.id == "verify-check", f"Task.id wrong: {t.id}"
    assert t.status == "pending"
    assert t.retry_count == 0
    assert t.max_retries == 3

if __name__ == "__main__":
    from unittest.mock import MagicMock

    checks = [
        ("logging_idempotent", logging_idempotent),
        ("request_id_contextvar", request_id_contextvar),
        ("memory_client_methods", memory_client_methods),
        ("sync_result_deleted", sync_result_deleted),
        ("webhook_methods", webhook_methods),
        ("embeddings_utilities", embeddings_utilities),
        ("task_structure", task_structure),
        ("obsidian_sync_vault", obsidian_sync_vault),
        ("notion_sync_import", notion_sync_import),
        ("api_endpoints", api_endpoints),
        ("tasks_module", tasks_module),
    ]

    results = [check(name, fn) for name, fn in checks]
    print()
    passed = sum(results)
    total = len(results)
    print(f"Results: {passed}/{total} passed")
    if not all(results):
        sys.exit(1)
    print("All checks passed")