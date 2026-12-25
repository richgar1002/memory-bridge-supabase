"""Targeted API tests for configuration-sensitive helpers and routes."""

from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

import api


def test_validate_vault_path_allows_any_path_when_sync_root_unset(monkeypatch):
    monkeypatch.delenv("MEMORY_BRIDGE_SYNC_ROOT", raising=False)

    vault_path = str(Path("vault").resolve())

    assert api.validate_vault_path(vault_path) == vault_path


def test_validate_vault_path_rejects_paths_outside_sync_root(monkeypatch, tmp_path):
    allowed_root = tmp_path / "allowed"
    outside_root = tmp_path / "outside"
    allowed_root.mkdir()
    outside_root.mkdir()

    monkeypatch.setenv("MEMORY_BRIDGE_SYNC_ROOT", str(allowed_root))

    try:
        api.validate_vault_path(str(outside_root))
    except api.HTTPException as exc:
        assert exc.status_code == 400
        assert exc.detail == "vault_path must be within MEMORY_BRIDGE_SYNC_ROOT"
    else:
        raise AssertionError("Expected validate_vault_path to reject outside root")


def test_validate_vault_path_allows_paths_inside_sync_root(monkeypatch, tmp_path):
    allowed_root = tmp_path / "allowed"
    nested_vault = allowed_root / "vault"
    nested_vault.mkdir(parents=True)

    monkeypatch.setenv("MEMORY_BRIDGE_SYNC_ROOT", str(allowed_root))

    assert api.validate_vault_path(str(nested_vault)) == str(nested_vault.resolve())


def test_sync_obsidian_rejects_vault_outside_sync_root(monkeypatch, tmp_path):
    allowed_root = tmp_path / "allowed"
    outside_root = tmp_path / "outside"
    allowed_root.mkdir()
    outside_root.mkdir()
    monkeypatch.setenv("MEMORY_BRIDGE_SYNC_ROOT", str(allowed_root))

    app = TestClient(api.app)
    api.app.dependency_overrides[api.get_current_user] = lambda: api.AuthenticatedUser(
        user_id="test-user",
        token="jwt-token",
    )

    response = app.post("/sync/obsidian", json={"vault_path": str(outside_root), "force": False})

    api.app.dependency_overrides.clear()
    assert response.status_code == 400
    assert response.json()["detail"] == "vault_path must be within MEMORY_BRIDGE_SYNC_ROOT"


def test_sync_obsidian_accepts_vault_inside_sync_root(monkeypatch, tmp_path):
    allowed_root = tmp_path / "allowed"
    nested_vault = allowed_root / "vault"
    nested_vault.mkdir(parents=True)
    monkeypatch.setenv("MEMORY_BRIDGE_SYNC_ROOT", str(allowed_root))

    app = TestClient(api.app)
    api.app.dependency_overrides[api.get_current_user] = lambda: api.AuthenticatedUser(
        user_id="test-user",
        token="jwt-token",
    )

    mock_client = MagicMock()
    mock_client.create_task.return_value = {"id": "task-123"}

    with patch("api.create_user_client", return_value=mock_client):
        with patch("obsidian_sync.create_obsidian_sync") as create_sync_mock:
            sync_instance = MagicMock()
            sync_instance.sync_bidirectional.return_value = {"status": "success"}
            create_sync_mock.return_value = sync_instance

            response = app.post(
                "/sync/obsidian",
                json={"vault_path": str(nested_vault), "force": True},
            )

    api.app.dependency_overrides.clear()
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "queued"
    assert body["vault_path"] == str(nested_vault.resolve())
    assert body["task_id"] == "task-123"
    create_sync_mock.assert_called_once()
    assert create_sync_mock.call_args.args[0] == str(nested_vault.resolve())


class TestRateLimiter:
    """Unit tests for _check_rate_limit."""

    def setup_method(self):
        import api
        # Isolate each test with a unique key prefix so bucket state doesn't bleed
        self._api = api

    def _unique_key(self, tag: str) -> str:
        import uuid
        return f"test-{tag}-{uuid.uuid4().hex}"

    def test_allows_requests_within_limit(self):
        key = self._unique_key("within")
        for _ in range(5):
            assert self._api._check_rate_limit(key, 5) is True

    def test_blocks_request_over_limit(self):
        key = self._unique_key("over")
        for _ in range(5):
            self._api._check_rate_limit(key, 5)
        assert self._api._check_rate_limit(key, 5) is False

    def test_independent_keys_dont_share_quota(self):
        key_a = self._unique_key("indep-a")
        key_b = self._unique_key("indep-b")
        for _ in range(5):
            self._api._check_rate_limit(key_a, 5)
        assert self._api._check_rate_limit(key_b, 5) is True

    def test_rate_limit_endpoint_returns_429(monkeypatch, tmp_path):
        import api as api_module
        from fastapi.testclient import TestClient

        app = TestClient(api_module.app)
        api_module.app.dependency_overrides[api_module.get_current_user] = (
            lambda: api_module.AuthenticatedUser(user_id="rl-user", token="tok")
        )
        # Exhaust the embed limit (default 10) using a unique auth value so it's isolated
        unique_auth = "Bearer rl-test-unique-" + __import__("uuid").uuid4().hex
        mock_client = MagicMock()
        mock_client.create_task.return_value = {"id": "t-1"}
        mock_client.get_memory.return_value = {"id": "m-1", "title": "T", "content": "C"}

        with patch("api.create_user_client", return_value=mock_client):
            with patch.dict("os.environ", {"RATE_LIMIT_EMBED": "2"}):
                for _ in range(2):
                    app.post("/embed", json={"memory_id": "m-1"}, headers={"Authorization": unique_auth})
                response = app.post("/embed", json={"memory_id": "m-1"}, headers={"Authorization": unique_auth})

        api_module.app.dependency_overrides.clear()
        assert response.status_code == 429
        assert response.headers.get("Retry-After") == "60"


def test_embed_batch_queues_task(monkeypatch, tmp_path):
    app = TestClient(api.app)
    api.app.dependency_overrides[api.get_current_user] = lambda: api.AuthenticatedUser(
        user_id="test-user",
        token="jwt-token",
    )

    mock_client = MagicMock()
    mock_client.create_task.return_value = {"id": "batch-task-1"}

    with patch("api.create_user_client", return_value=mock_client):
        response = app.post("/embed/batch", json={"force": False})

    api.app.dependency_overrides.clear()
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "queued"
    assert body["task_id"] == "batch-task-1"
    assert body["model"] in ("nomic-embed-text", "text-embedding-3-small")
    mock_client.create_task.assert_called_once()


def test_embed_batch_accepts_explicit_model(monkeypatch, tmp_path):
    app = TestClient(api.app)
    api.app.dependency_overrides[api.get_current_user] = lambda: api.AuthenticatedUser(
        user_id="test-user",
        token="jwt-token",
    )

    mock_client = MagicMock()
    mock_client.create_task.return_value = {"id": "batch-task-2"}

    with patch("api.create_user_client", return_value=mock_client):
        response = app.post("/embed/batch", json={"model": "text-embedding-3-small", "force": True})

    api.app.dependency_overrides.clear()
    assert response.status_code == 200
    assert response.json()["model"] == "text-embedding-3-small"


class TestExport:

    def _make_app(self, mock_client):
        app = TestClient(api.app)
        api.app.dependency_overrides[api.get_current_user] = lambda: api.AuthenticatedUser(
            user_id="test-user", token="jwt-token"
        )
        return app

    def test_export_returns_expected_structure(self):
        mock_client = MagicMock()
        mock_client.get_memories.return_value = [
            {"id": "m1", "title": "T", "content": "C", "content_hash": "h1"}
        ]
        mock_client.get_collections.return_value = [{"id": "c1", "name": "Col"}]
        app = self._make_app(mock_client)

        with patch("api.create_user_client", return_value=mock_client):
            response = app.get("/export")

        api.app.dependency_overrides.clear()
        assert response.status_code == 200
        body = response.json()
        assert body["version"] == "1.0"
        assert "exported_at" in body
        assert len(body["memories"]) == 1
        assert len(body["collections"]) == 1

    def test_export_paginates_until_short_page(self):
        full_page = [{"id": f"m{i}", "title": "T", "content": "C"} for i in range(100)]
        short_page = [{"id": "m100", "title": "T", "content": "C"}]
        mock_client = MagicMock()
        mock_client.get_memories.side_effect = [full_page, short_page]
        mock_client.get_collections.return_value = []
        app = self._make_app(mock_client)

        with patch("api.create_user_client", return_value=mock_client):
            response = app.get("/export")

        api.app.dependency_overrides.clear()
        assert response.status_code == 200
        assert len(response.json()["memories"]) == 101
        assert mock_client.get_memories.call_count == 2


class TestImport:

    def _make_app(self, mock_client):
        app = TestClient(api.app)
        api.app.dependency_overrides[api.get_current_user] = lambda: api.AuthenticatedUser(
            user_id="test-user", token="jwt-token"
        )
        return app

    def test_import_creates_new_memories(self):
        mock_client = MagicMock()
        mock_client.get_collections.return_value = []
        mock_client.get_memory_by_content_hash.return_value = None
        mock_client.create_memory.return_value = {"id": "new-mem"}
        app = self._make_app(mock_client)

        with patch("api.create_user_client", return_value=mock_client):
            response = app.post("/import", json={
                "memories": [{"title": "T", "content": "C", "content_hash": "h1"}]
            })

        api.app.dependency_overrides.clear()
        assert response.status_code == 200
        body = response.json()
        assert body["memories_created"] == 1
        assert body["memories_skipped"] == 0
        mock_client.create_memory.assert_called_once()

    def test_import_skips_existing_by_content_hash(self):
        mock_client = MagicMock()
        mock_client.get_collections.return_value = []
        mock_client.get_memory_by_content_hash.return_value = {"id": "existing"}
        app = self._make_app(mock_client)

        with patch("api.create_user_client", return_value=mock_client):
            response = app.post("/import", json={
                "memories": [{"title": "T", "content": "C", "content_hash": "h1"}]
            })

        api.app.dependency_overrides.clear()
        body = response.json()
        assert body["memories_skipped"] == 1
        assert body["memories_created"] == 0
        mock_client.create_memory.assert_not_called()

    def test_import_force_bypasses_hash_check(self):
        mock_client = MagicMock()
        mock_client.get_collections.return_value = []
        mock_client.create_memory.return_value = {"id": "new-mem"}
        app = self._make_app(mock_client)

        with patch("api.create_user_client", return_value=mock_client):
            response = app.post("/import", json={
                "force": True,
                "memories": [{"title": "T", "content": "C", "content_hash": "h1"}],
            })

        api.app.dependency_overrides.clear()
        mock_client.get_memory_by_content_hash.assert_not_called()
        assert response.json()["memories_created"] == 1

    def test_import_creates_missing_collections_and_remaps_id(self):
        mock_client = MagicMock()
        mock_client.get_collections.return_value = []
        mock_client.create_collection.return_value = {"id": "new-col-id", "name": "MyCol"}
        mock_client.get_memory_by_content_hash.return_value = None
        mock_client.create_memory.return_value = {"id": "new-mem"}
        app = self._make_app(mock_client)

        with patch("api.create_user_client", return_value=mock_client):
            response = app.post("/import", json={
                "collections": [{"id": "old-col-id", "name": "MyCol"}],
                "memories": [{"title": "T", "content": "C", "collection_id": "old-col-id"}],
            })

        api.app.dependency_overrides.clear()
        assert response.status_code == 200
        assert response.json()["collections_created"] == 1
        call_kwargs = mock_client.create_memory.call_args.kwargs
        assert call_kwargs["collection_id"] == "new-col-id"

    def test_import_skips_existing_collections_by_name(self):
        mock_client = MagicMock()
        mock_client.get_collections.return_value = [{"id": "existing-col", "name": "MyCol"}]
        mock_client.get_memory_by_content_hash.return_value = None
        mock_client.create_memory.return_value = {"id": "new-mem"}
        app = self._make_app(mock_client)

        with patch("api.create_user_client", return_value=mock_client):
            response = app.post("/import", json={
                "collections": [{"id": "old-col-id", "name": "MyCol"}],
                "memories": [{"title": "T", "content": "C", "collection_id": "old-col-id"}],
            })

        api.app.dependency_overrides.clear()
        mock_client.create_collection.assert_not_called()
        assert response.json()["collections_created"] == 0
        call_kwargs = mock_client.create_memory.call_args.kwargs
        assert call_kwargs["collection_id"] == "existing-col"


def test_main_runs_uvicorn_with_expected_defaults(monkeypatch):
    uvicorn_module = MagicMock()
    with patch.dict("sys.modules", {"uvicorn": uvicorn_module}):
        monkeypatch.delenv("HOST", raising=False)
        monkeypatch.delenv("PORT", raising=False)
        api.main()

    uvicorn_module.run.assert_called_once_with("api:app", host="127.0.0.1", port=8003)
