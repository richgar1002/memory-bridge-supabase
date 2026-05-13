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

    with patch("api.create_user_client", return_value=MagicMock()) as create_user_client_mock:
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
    assert response.json() == {"status": "queued", "vault_path": str(nested_vault.resolve())}
    create_user_client_mock.assert_called_once_with("test-user", "jwt-token")
    create_sync_mock.assert_called_once()
    assert create_sync_mock.call_args.args[0] == str(nested_vault.resolve())


def test_main_runs_uvicorn_with_expected_defaults(monkeypatch):
    uvicorn_module = MagicMock()
    with patch.dict("sys.modules", {"uvicorn": uvicorn_module}):
        monkeypatch.delenv("HOST", raising=False)
        monkeypatch.delenv("PORT", raising=False)
        api.main()

    uvicorn_module.run.assert_called_once_with("api:app", host="127.0.0.1", port=8003)
