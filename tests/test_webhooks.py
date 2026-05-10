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