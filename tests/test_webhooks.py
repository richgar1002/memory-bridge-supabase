"""Tests for Notion webhook handler."""

import pytest
import hashlib
import hmac
import json
from unittest.mock import MagicMock, patch

from webhooks import NotionWebhookHandler, create_notion_webhook_handler


def make_signature(secret: str, payload: bytes) -> str:
    """Compute the expected v0= signature for a given secret and payload."""
    digest = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
    return f"v0={digest}"


class TestVerifySignature:
    """Test HMAC-SHA256 signature verification."""

    @pytest.fixture
    def handler(self):
        client = MagicMock()
        return NotionWebhookHandler(memory_client=client)

    def test_valid_signature(self, handler):
        secret = "test-secret"
        payload = b'{"type":"page.created","page":{"id":"abc123"}}'
        sig = make_signature(secret, payload)

        assert handler.verify_signature(payload, sig, secret) is True

    def test_invalid_signature_wrong_secret(self, handler):
        secret = "test-secret"
        payload = b'{"type":"page.created"}'
        sig = make_signature("wrong-secret", payload)

        assert handler.verify_signature(payload, sig, secret) is False

    def test_invalid_signature_tampered_payload(self, handler):
        secret = "test-secret"
        payload = b'{"type":"page.created"}'
        sig = make_signature(secret, payload)
        tampered = b'{"type":"page.deleted"}'

        assert handler.verify_signature(tampered, sig, secret) is False

    def test_signature_with_no_v0_prefix(self, handler):
        secret = "test-secret"
        payload = b'{"type":"page.created"}'
        digest = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()

        # Missing "v0=" prefix should fail
        assert handler.verify_signature(payload, digest, secret) is False

    def test_signature_matching_any_case(self, handler):
        secret = "test-secret"
        payload = b'{"type":"page.created"}'
        sig = make_signature(secret, payload)
        # Upper-case variant also fails (header must match exactly)
        assert handler.verify_signature(payload, sig.upper(), secret) is False


class TestHandleEvent:
    """Test event routing."""

    @pytest.fixture
    def handler(self):
        client = MagicMock()
        client.get_sync_link.return_value = None
        client.delete_memory.return_value = True
        client.update_sync_link.return_value = {}
        client.log_memory_event.return_value = None
        return NotionWebhookHandler(memory_client=client)

    def test_unknown_event_ignored(self, handler):
        result = handler.handle_event({"type": "unknown_event"})
        assert result["status"] == "ignored"

    def test_no_page_id_ignored(self, handler):
        result = handler.handle_event({"type": "page.created"})
        assert result["status"] == "ignored"
        assert result["reason"] == "no_page_id"

    def test_page_created_queued_when_no_notion_client(self, handler):
        event = {"type": "page.created", "entity": {"type": "page", "id": "page-abc"}}
        result = handler.handle_event(event)
        assert result["status"] == "queued"

    def test_page_updated_queues_when_no_notion_client(self, handler):
        handler.memory_client.get_sync_link.return_value = {"id": "link-1"}
        event = {"type": "page.updated", "entity": {"type": "page", "id": "page-abc"}}
        result = handler.handle_event(event)
        assert result["status"] == "queued"

    def test_page_deleted_with_no_sync_link_ignored(self, handler):
        event = {"type": "page.deleted", "entity": {"type": "page", "id": "page-abc"}}
        result = handler.handle_event(event)
        assert result["status"] == "ignored"
        assert result["reason"] == "no_sync_link"

    def test_page_deleted_soft_deletes_memory(self, handler):
        handler.memory_client.get_sync_link.return_value = {
            "id": "link-1",
            "memory_id": "mem-123",
        }
        event = {"type": "page.deleted", "entity": {"type": "page", "id": "page-abc"}}
        result = handler.handle_event(event)

        assert result["status"] == "deleted"
        handler.memory_client.delete_memory.assert_called_once_with("mem-123", soft=True)
        handler.memory_client.update_sync_link.assert_called_once_with("link-1", sync_state="orphaned")
        handler.memory_client.log_memory_event.assert_called_once()

    def test_conflicted_page_update_skipped(self, handler):
        handler.memory_client.get_sync_link.return_value = {
            "id": "link-1",
            "memory_id": "mem-123",
            "sync_state": "conflicted",
        }
        event = {"type": "page.updated", "entity": {"type": "page", "id": "page-abc"}}
        result = handler.handle_event(event)

        assert result["status"] == "skipped"
        assert result["reason"] == "conflict"


class TestHandleBatch:
    """Test batch event deduplication."""

    @pytest.fixture
    def handler(self):
        client = MagicMock()
        client.get_sync_link.return_value = None
        return NotionWebhookHandler(memory_client=client)

    def test_batch_deduplicates_by_page_id(self, handler):
        """If the same page_id appears multiple times, only the first event is processed."""
        events = [
            {"type": "page.updated", "entity": {"type": "page", "id": "page-dupe"}},
            {"type": "page.updated", "entity": {"type": "page", "id": "page-dupe"}},
            {"type": "page.created", "entity": {"type": "page", "id": "page-dupe"}},
        ]
        result = handler.handle_batch(events)

        # All 3 submitted but only 1 counts as processed (dedup)
        assert result["total"] == 3
        # 3 results but only first is non-ignored
        processed = [r for r in result["results"] if r.get("status") != "ignored"]
        assert len(processed) == 1

    def test_batch_empty_list(self, handler):
        result = handler.handle_batch([])
        assert result["total"] == 0
        assert result["results"] == []


class TestPageIdExtraction:
    """Test _extract_page_id from various Notion event shapes."""

    @pytest.fixture
    def handler(self):
        client = MagicMock()
        return NotionWebhookHandler(memory_client=client)

    def test_entity_page(self, handler):
        event = {"entity": {"type": "page", "id": "page-from-entity"}}
        assert handler._extract_page_id(event) == "page-from-entity"

    def test_data_id(self, handler):
        event = {"data": {"id": "page-from-data"}}
        assert handler._extract_page_id(event) == "page-from-data"

    def test_page_key(self, handler):
        event = {"page": {"id": "page-from-page-key"}}
        assert handler._extract_page_id(event) == "page-from-page-key"

    def test_prefers_entity_over_data(self, handler):
        """When multiple sources exist, entity takes precedence."""
        event = {
            "entity": {"type": "page", "id": "from-entity"},
            "data": {"id": "from-data"},
            "page": {"id": "from-page"},
        }
        assert handler._extract_page_id(event) == "from-entity"


class TestCreateWebhookHandler:
    """Test factory function."""

    def test_factory_returns_handler_instance(self):
        client = MagicMock()
        handler = create_notion_webhook_handler(client)
        assert isinstance(handler, NotionWebhookHandler)
        assert handler.memory_client is client
        assert handler.notion_client is None


class TestNotionWebhookEndpoint:
    """Test the /webhooks/notion endpoint in api.py."""

    @pytest.fixture
    def client(self):
        from fastapi.testclient import TestClient
        import os
        # Use placeholder credentials so lifespan starts cleanly
        os.environ["SUPABASE_URL"] = "https://placeholder.supabase.co"
        os.environ["SUPABASE_SERVICE_KEY"] = "placeholder-key"
        os.environ.pop("NOTION_WEBHOOK_SECRET", None)  # no secret = skip verification
        from api import app
        return TestClient(app)

    def test_webhook_route_exists(self, client):
        """POST /webhooks/notion returns 200 when event is valid JSON."""
        import hashlib, hmac
        payload = b'{"type":"page.created","entity":{"type":"page","id":"abc123"}}'
        resp = client.post("/webhooks/notion", content=payload)
        assert resp.status_code == 200
        assert resp.json()["status"] == "received"

    def test_missing_signature_rejected_when_secret_set(self, client):
        """With NOTION_WEBHOOK_SECRET set, missing signature returns 401."""
        import os
        os.environ["NOTION_WEBHOOK_SECRET"] = "test-secret"
        payload = b'{"type":"page.created"}'
        resp = client.post("/webhooks/notion", content=payload)
        assert resp.status_code == 401
        os.environ.pop("NOTION_WEBHOOK_SECRET", None)

    def test_invalid_signature_rejected(self, client):
        """With secret set, wrong signature returns 401."""
        import os, hashlib, hmac
        os.environ["NOTION_WEBHOOK_SECRET"] = "test-secret"
        payload = b'{"type":"page.created"}'
        sig = "v0=" + hmac.new(b"wrong", payload, hashlib.sha256).hexdigest()
        resp = client.post("/webhooks/notion", content=payload, headers={"X-Notion-Signature": sig})
        assert resp.status_code == 401
        os.environ.pop("NOTION_WEBHOOK_SECRET", None)

    def test_valid_signature_accepted(self, client):
        """With secret set, valid HMAC signature returns 200."""
        import os, hashlib, hmac
        os.environ["NOTION_WEBHOOK_SECRET"] = "test-secret"
        payload = b'{"type":"page.created","entity":{"type":"page","id":"abc123"}}'
        digest = hmac.new(b"test-secret", payload, hashlib.sha256).hexdigest()
        sig = f"v0={digest}"
        resp = client.post("/webhooks/notion", content=payload, headers={"X-Notion-Signature": sig})
        assert resp.status_code == 200
        os.environ.pop("NOTION_WEBHOOK_SECRET", None)

    def test_dispatch_skips_when_no_sync_link_found(self, client):
        """Dispatch logs warning and skips create_memory_client when no user can be resolved."""
        import os, unittest.mock as mock
        os.environ.pop("NOTION_WEBHOOK_SECRET", None)
        payload = b'{"type":"page.created","entity":{"type":"page","id":"abc123"}}'

        admin_mock = mock.MagicMock()
        (admin_mock.table.return_value
         .select.return_value.eq.return_value.eq.return_value
         .limit.return_value.execute.return_value) = mock.MagicMock(data=[])

        with mock.patch("api.get_supabase_admin", return_value=admin_mock):
            with mock.patch("api.create_memory_client") as mock_create:
                resp = client.post("/webhooks/notion", content=payload)

        assert resp.status_code == 200
        mock_create.assert_not_called()

    def test_dispatch_creates_user_scoped_client_from_sync_link(self, client):
        """Dispatch creates MemoryClient with user_id resolved from sync_links."""
        import os, unittest.mock as mock
        os.environ.pop("NOTION_WEBHOOK_SECRET", None)
        payload = b'{"type":"page.updated","entity":{"type":"page","id":"page-abc"}}'

        admin_mock = mock.MagicMock()
        (admin_mock.table.return_value
         .select.return_value.eq.return_value.eq.return_value
         .limit.return_value.execute.return_value) = mock.MagicMock(
            data=[{"user_id": "user-resolved"}]
        )

        with mock.patch("api.get_supabase_admin", return_value=admin_mock):
            with mock.patch("api.create_memory_client") as mock_create:
                mock_create.return_value = mock.MagicMock()
                with mock.patch("webhooks.create_notion_webhook_handler") as mock_handler_factory:
                    mock_handler_factory.return_value = mock.MagicMock()
                    resp = client.post("/webhooks/notion", content=payload)

        assert resp.status_code == 200
        mock_create.assert_called_once()
        _, kwargs = mock_create.call_args
        assert kwargs.get("user_id") == "user-resolved"
        assert "service_role" not in kwargs