"""
Notion Webhook Handler
Receives Notion webhook events and triggers sync for changed pages.
This is the event-driven counterpart to batch sync.
"""

import hashlib
import hmac
import logging
from typing import Callable, Dict, List, Optional

from client import MemoryClient

logger = logging.getLogger(__name__)


class NotionWebhookHandler:
    def __init__(
        self,
        memory_client: MemoryClient,
        notion_client=None,
        on_sync_callback: Optional[Callable] = None,
    ):
        self.memory_client = memory_client
        self.notion_client = notion_client
        self.on_sync_callback = on_sync_callback

    def verify_signature(self, payload: bytes, signature: str, secret: str) -> bool:
        """Verify Notion webhook signature using HMAC-SHA256 with constant-time comparison.

        Notion sends: "v0=<hex_digest>" where the digest is HMAC-SHA256(secret, payload).
        """
        expected = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
        expected_header = f"v0={expected}"
        return hmac.compare_digest(expected_header, signature)

    def handle_event(self, event: Dict) -> Dict:
        event_type = event.get("type", "unknown")
        page_id = self._extract_page_id(event)

        if not page_id:
            logger.debug("Ignoring event with no page_id: %s", event_type)
            return {"status": "ignored", "reason": "no_page_id"}

        logger.info("Handling Notion event: %s for page %s", event_type, page_id)

        handlers = {
            "page.created": self._handle_page_created,
            "page.updated": self._handle_page_updated,
            "page.deleted": self._handle_page_deleted,
            "page.properties_changed": self._handle_page_updated,
        }

        handler = handlers.get(event_type)
        if handler:
            return handler(event, page_id)
        else:
            logger.warning("Unknown event type: %s", event_type)
            return {"status": "ignored", "reason": f"unknown_event_type:{event_type}"}

    def _extract_page_id(self, event: Dict) -> Optional[str]:
        entity = event.get("entity", {})
        if entity.get("type") == "page":
            return entity.get("id")
        data = event.get("data", {})
        if data.get("id"):
            return data["id"]
        page = event.get("page", {})
        if page.get("id"):
            return page["id"]
        return None

    def _handle_page_created(self, event: Dict, page_id: str) -> Dict:
        if not self.notion_client:
            return self._queue_sync_task("notion_page_created", page_id, event)
        return self._sync_single_page(page_id, "created")

    def _handle_page_updated(self, event: Dict, page_id: str) -> Dict:
        existing = self.memory_client.get_sync_link("notion", page_id)
        if not existing:
            logger.info("Page %s updated but no sync link exists yet, treating as created", page_id)
            return self._handle_page_created(event, page_id)

        sync_state = existing.get("sync_state", "linked")
        if sync_state == "conflicted":
            logger.warning("Skipping update for conflicted page: %s", page_id)
            return {"status": "skipped", "reason": "conflict"}

        if not self.notion_client:
            return self._queue_sync_task("notion_page_updated", page_id, event)
        return self._sync_single_page(page_id, "updated")

    def _handle_page_deleted(self, event: Dict, page_id: str) -> Dict:
        existing = self.memory_client.get_sync_link("notion", page_id)
        if not existing:
            logger.info("Page %s deleted but no sync link found", page_id)
            return {"status": "ignored", "reason": "no_sync_link"}

        memory_id = existing.get("memory_id")
        if memory_id:
            self.memory_client.delete_memory(memory_id, soft=True)
            logger.info("Soft-deleted memory %s for deleted Notion page %s", memory_id, page_id)

        self.memory_client.update_sync_link(existing["id"], sync_state="orphaned")
        self.memory_client.log_memory_event(
            memory_id=memory_id or "unknown",
            event_type="deleted",
            actor_type="adapter",
            payload={"provider": "notion", "external_id": page_id, "reason": "page_deleted"},
        )

        if self.on_sync_callback:
            self.on_sync_callback({"type": "deleted", "page_id": page_id, "memory_id": memory_id})

        return {"status": "deleted", "page_id": page_id}

    def _sync_single_page(self, page_id: str, action: str) -> Dict:
        if not self.notion_client:
            return {"status": "error", "reason": "no_notion_client"}

        try:
            from notion_sync import NotionSync, SyncDirection

            sync = NotionSync(
                notion_client=self.notion_client,
                memory_client=self.memory_client,
                direction=SyncDirection.NOTION_TO_SUPABASE,
            )
            page = sync._parse_page(
                self.notion_client.pages.retrieve(page_id=page_id)
            )
            if not page:
                return {"status": "error", "reason": "parse_failed"}

            result = self.memory_client.upsert_memory_from_sync(
                provider="notion",
                external_id=page_id,
                title=page["title"],
                content=page["content"],
                tags=["notion"],
                metadata=page.get("metadata", {}),
                remote_updated_at=page.get("edited"),
            )

            if self.on_sync_callback:
                self.on_sync_callback({"type": action, "page_id": page_id, "result": result})

            return {"status": "synced", "page_id": page_id, "action": result.get("action", action)}
        except Exception as e:
            logger.error("Failed to sync page %s: %s", page_id, e)
            return {"status": "error", "reason": str(e)}

    def _queue_sync_task(self, task_type: str, page_id: str, event: Dict) -> Dict:
        try:
            task = self.memory_client.create_task(
                agent_name="bridge",
                task_type=task_type,
                input_data={
                    "provider": "notion",
                    "page_id": page_id,
                    "event_type": event.get("type", "unknown"),
                },
            )
            logger.info("Queued sync task %s for page %s", task.get("id"), page_id)
            return {"status": "queued", "task_id": task.get("id"), "page_id": page_id}
        except Exception as e:
            logger.error("Failed to queue sync task: %s", e)
            return {"status": "error", "reason": str(e)}

    def handle_batch(self, events: List[Dict]) -> Dict:
        results = []
        seen_pages = set()
        for event in events:
            page_id = self._extract_page_id(event)
            if page_id and page_id in seen_pages:
                continue
            if page_id:
                seen_pages.add(page_id)
            results.append(self.handle_event(event))

        summary = {"total": len(events), "results": results}
        logger.info("Batch processed %d events", len(events))
        return summary


def create_notion_webhook_handler(
    memory_client: MemoryClient,
    notion_client=None,
    on_sync_callback: Optional[Callable] = None,
) -> NotionWebhookHandler:
    return NotionWebhookHandler(
        memory_client=memory_client,
        notion_client=notion_client,
        on_sync_callback=on_sync_callback,
    )