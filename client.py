"""
Memory Client - Production Version
Comprehensive error handling, retry logic, logging, embedding & task methods.
"""

import hashlib
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from supabase import create_client

logger = logging.getLogger(__name__)


class ClientError(Exception):
    pass


class AuthenticationError(ClientError):
    pass


class NotFoundError(ClientError):
    pass


class RateLimitError(ClientError):
    pass


class ConflictError(ClientError):
    pass


@dataclass
class ClientConfig:
    max_retries: int = 3
    retry_delay: float = 2.0
    timeout: int = 30
    verbose: bool = True


@dataclass
class TaskClaim:
    task_id: str
    agent_name: str
    task_type: str
    input_data: Dict
    priority: int
    max_retries: int
    retry_count: int
    claimed_at: str


class MemoryClient:

    def __init__(self, supabase_url: str, supabase_key: str, user_id: str = None, config: ClientConfig = None):
        self.supabase = create_client(supabase_url, supabase_key)
        self.user_id = user_id
        self.config = config or ClientConfig()
        self._user_token = None

        logger.info("Memory client initialized for user: %s", user_id)

    def set_user_token(self, url: str, token: str) -> None:
        """Set the user's JWT for authenticated requests.

        When a token is set, it is used to authenticate Supabase requests so that
        RLS policies enforce user isolation. Without a token, the service-role key
        is used and RLS is bypassed.
        """
        self._user_token = token
        self.supabase = create_client(url, token)

    def _retry_with_backoff(self, func, *args, **kwargs) -> Any:
        last_error = None

        for attempt in range(1, self.config.max_retries + 1):
            try:
                return func(*args, **kwargs)
            except Exception as e:
                last_error = e
                error_msg = str(e).lower()

                if "rate limit" in error_msg or "429" in error_msg:
                    logger.warning("Rate limited, attempt %d", attempt)
                    if attempt < self.config.max_retries:
                        delay = self.config.retry_delay * (2 ** (attempt - 1))
                        time.sleep(delay)
                        continue
                    raise RateLimitError(f"Rate limited after {attempt} attempts: {e}") from e

                if "auth" in error_msg or "unauthorized" in error_msg or "401" in error_msg:
                    raise AuthenticationError(f"Authentication failed: {e}") from e

                if "not found" in error_msg or "404" in error_msg:
                    raise NotFoundError(f"Resource not found: {e}") from e

                logger.warning("Attempt %d failed: %s", attempt, e)
                if attempt < self.config.max_retries:
                    delay = self.config.retry_delay * (2 ** (attempt - 1))
                    logger.info("Retrying in %ss...", delay)
                    time.sleep(delay)
                else:
                    raise

    def _uuid(self, val: Optional[str] = None) -> Optional[str]:
        if val is None:
            return None
        try:
            return str(uuid.UUID(val)) if isinstance(val, str) else str(val)
        except (ValueError, AttributeError):
            return val

    # --- Collections ---

    def create_collection(self, name: str, description: str = None) -> Dict:
        try:
            def op():
                return self.supabase.table("collections").insert({
                    "name": name,
                    "description": description,
                    "user_id": self.user_id,
                }).execute()

            result = self._retry_with_backoff(op)
            logger.info("Created collection: %s", name)
            return result.data[0]
        except Exception as e:
            logger.error("Failed to create collection: %s", e)
            raise ClientError(f"Failed to create collection: {e}") from e

    def get_collections(self) -> List[Dict]:
        try:
            def op():
                return self.supabase.table("collections").select("*").eq("user_id", self.user_id).execute()

            result = self._retry_with_backoff(op)
            return result.data or []
        except Exception as e:
            logger.error("Failed to get collections: %s", e)
            return []

    def get_collection(self, collection_id: str) -> Optional[Dict]:
        try:
            def op():
                return self.supabase.table("collections").select("*").eq("id", collection_id).eq("user_id", self.user_id).execute()

            result = self._retry_with_backoff(op)
            return result.data[0] if result.data else None
        except Exception as e:
            logger.error("Failed to get collection: %s", e)
            return None

    def update_collection(self, collection_id: str, name: str = None, description: str = None) -> Optional[Dict]:
        try:
            data = {}
            if name is not None:
                data["name"] = name
            if description is not None:
                data["description"] = description
            if not data:
                return self.get_collection(collection_id)

            def op():
                return self.supabase.table("collections").update(data).eq("id", collection_id).eq("user_id", self.user_id).execute()

            result = self._retry_with_backoff(op)
            logger.info("Updated collection: %s", collection_id)
            return result.data[0] if result.data else None
        except Exception as e:
            logger.error("Failed to update collection: %s", e)
            raise ClientError(f"Failed to update collection: {e}") from e

    def delete_collection(self, collection_id: str) -> bool:
        try:
            def op():
                return self.supabase.table("collections").delete().eq("id", collection_id).eq("user_id", self.user_id).execute()

            self._retry_with_backoff(op)
            logger.info("Deleted collection: %s", collection_id)
            return True
        except Exception as e:
            logger.error("Failed to delete collection: %s", e)
            return False

    # --- Memories ---

    def create_memory(
        self,
        title: str,
        content: str,
        tags: List[str] = None,
        source: str = None,
        collection_id: str = None,
        metadata: Dict = None,
    ) -> Dict:
        try:
            content_hash = self.compute_content_hash(title, content, metadata)
            insert_data = {
                "title": title,
                "content": content,
                "content_plain": content,
                "tags": tags or [],
                "source": source,
                "collection_id": collection_id,
                "user_id": self.user_id,
                "metadata": metadata or {},
                "content_hash": content_hash,
            }

            def op():
                return self.supabase.table("memories").insert(insert_data).execute()

            result = self._retry_with_backoff(op)
            memory = result.data[0]
            logger.info("Created memory: %s", title)
            return memory
        except Exception as e:
            logger.error("Failed to create memory: %s", e)
            raise ClientError(f"Failed to create memory: {e}") from e

    def get_memories(self, collection_id: str = None, limit: int = 50, offset: int = 0, status: str = None) -> List[Dict]:
        try:
            query = (
                self.supabase.table("memories")
                .select("*")
                .eq("user_id", self.user_id)
                .is_("deleted_at", "null")
                .order("created_at", desc=True)
            )

            if collection_id:
                query = query.eq("collection_id", collection_id)
            if status:
                query = query.eq("status", status)

            query = query.range(offset, offset + limit - 1)

            def op():
                return query.execute()

            result = self._retry_with_backoff(op)
            return result.data or []
        except Exception as e:
            logger.error("Failed to get memories: %s", e)
            return []

    def get_memory(self, memory_id: str) -> Optional[Dict]:
        try:
            def op():
                return self.supabase.table("memories").select("*").eq("id", memory_id).eq("user_id", self.user_id).execute()

            result = self._retry_with_backoff(op)
            if not result.data:
                return None
            mem = result.data[0]
            if mem.get("deleted_at"):
                return None
            return mem
        except Exception as e:
            logger.error("Failed to get memory: %s", e)
            return None

    def get_stored_embedding_dimension(self) -> Optional[int]:
        """Return vector dimension of the first stored embedding, or None if none exist."""
        try:
            def op():
                return (
                    self.supabase.table("memory_embeddings")
                    .select("embedding")
                    .limit(1)
                    .execute()
                )
            result = self._retry_with_backoff(op)
            if result.data and result.data[0].get("embedding"):
                return len(result.data[0]["embedding"])
            return None
        except Exception as e:
            logger.warning("Could not check embedding dimension: %s", e)
            return None

    def get_memory_by_content_hash(self, content_hash: str) -> Optional[Dict]:
        try:
            def op():
                return (
                    self.supabase.table("memories")
                    .select("id, content_hash")
                    .eq("user_id", self.user_id)
                    .eq("content_hash", content_hash)
                    .is_("deleted_at", "null")
                    .limit(1)
                    .execute()
                )
            result = self._retry_with_backoff(op)
            return result.data[0] if result.data else None
        except Exception as e:
            logger.error("Failed to look up memory by content_hash: %s", e)
            return None

    def update_memory(
        self,
        memory_id: str,
        title: str = None,
        content: str = None,
        tags: List[str] = None,
        metadata: Dict = None,
    ) -> Optional[Dict]:
        try:
            data = {}
            if title is not None:
                data["title"] = title
            if content is not None:
                data["content"] = content
                data["content_plain"] = content
            if tags is not None:
                data["tags"] = tags
            if metadata is not None:
                data["metadata"] = metadata
            if not data:
                return self.get_memory(memory_id)

            current = self.get_memory(memory_id)
            if not current:
                return None

            new_title = title if title is not None else current.get("title", "")
            new_content = content if content is not None else current.get("content", "")
            new_metadata = metadata if metadata is not None else current.get("metadata", {})
            data["content_hash"] = self.compute_content_hash(new_title, new_content, new_metadata)
            data["revision"] = (current.get("revision", 1) or 1) + 1

            def op():
                return self.supabase.table("memories").update(data).eq("id", memory_id).eq("user_id", self.user_id).execute()

            result = self._retry_with_backoff(op)
            logger.info("Updated memory: %s", memory_id)
            return result.data[0] if result.data else None
        except Exception as e:
            logger.error("Failed to update memory: %s", e)
            raise ClientError(f"Failed to update memory: {e}") from e

    def delete_memory(self, memory_id: str, soft: bool = True) -> bool:
        try:
            if soft:
                now = datetime.now(timezone.utc).isoformat()
                def op():
                    return self.supabase.table("memories").update({
                        "deleted_at": now,
                        "status": "deleted",
                    }).eq("id", memory_id).eq("user_id", self.user_id).execute()
            else:
                def op():
                    return self.supabase.table("memories").delete().eq("id", memory_id).eq("user_id", self.user_id).execute()

            self._retry_with_backoff(op)
            logger.info("Deleted memory: %s (soft=%s)", memory_id, soft)
            return True
        except Exception as e:
            logger.error("Failed to delete memory: %s", e)
            return False

    # --- Derived Memories ---

    def create_derived_memory(
        self,
        parent_memory_id: str,
        kind: str,
        content: str,
        title: str = None,
        model_name: str = None,
        agent_name: str = None,
        metadata: Dict = None,
    ) -> Dict:
        content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        insert_data = {
            "user_id": self.user_id,
            "parent_memory_id": parent_memory_id,
            "kind": kind,
            "title": title,
            "content": content,
            "content_hash": content_hash,
            "model_name": model_name,
            "created_by_agent": agent_name,
            "metadata": metadata or {},
        }

        def op():
            return self.supabase.table("derived_memories").insert(insert_data).execute()

        result = self._retry_with_backoff(op)
        logger.info("Created derived memory (%s) for %s", kind, parent_memory_id)
        return result.data[0]

    def get_derived_memories(self, parent_memory_id: str = None, kind: str = None, limit: int = 50, offset: int = 0) -> List[Dict]:
        query = self.supabase.table("derived_memories").select("*").eq("user_id", self.user_id)
        if parent_memory_id:
            query = query.eq("parent_memory_id", parent_memory_id)
        if kind:
            query = query.eq("kind", kind)
        query = query.order("created_at", desc=True).range(offset, offset + limit - 1)

        def op():
            return query.execute()

        result = self._retry_with_backoff(op)
        return result.data or []

    # --- Embeddings ---

    def create_embedding(
        self,
        memory_id: str,
        chunk_index: int,
        chunk_text: str,
        chunk_hash: str,
        embedding: List[float],
        model: str = "nomic-embed-text",
        metadata: Dict = None,
    ) -> Dict:
        insert_data = {
            "user_id": self.user_id,
            "memory_id": memory_id,
            "chunk_index": chunk_index,
            "chunk_text": chunk_text,
            "chunk_hash": chunk_hash,
            "embedding": embedding,
            "embedding_model": model,
            "token_estimate": len(chunk_text.split()),
            "metadata": metadata or {},
        }

        def op():
            return self.supabase.table("memory_embeddings").insert(insert_data).execute()

        result = self._retry_with_backoff(op)
        return result.data[0]

    def get_embeddings_for_memory(self, memory_id: str) -> List[Dict]:
        def op():
            return (
                self.supabase.table("memory_embeddings")
                .select("id, chunk_index, chunk_hash, embedding_model, embedded_at")
                .eq("memory_id", memory_id)
                .order("chunk_index")
                .execute()
            )

        result = self._retry_with_backoff(op)
        return result.data or []

    def delete_embeddings_for_memory(self, memory_id: str) -> int:
        def op():
            return (
                self.supabase.table("memory_embeddings")
                .delete()
                .eq("memory_id", memory_id)
                .execute()
            )

        result = self._retry_with_backoff(op)
        return len(result.data) if result.data else 0

    # --- Search ---

    def search(self, query: str, limit: int = 10) -> List[Dict]:
        try:
            user_uuid = self._uuid(self.user_id)

            def op():
                return self.supabase.rpc(
                    "search_memories_fts",
                    {"p_user_id": user_uuid, "p_query": query, "p_limit": limit},
                ).execute()

            result = self._retry_with_backoff(op)
            return result.data or []
        except Exception as e:
            logger.warning("FTS search failed, falling back to basic: %s", e)
            return self._basic_search(query, limit)

    def _basic_search(self, query: str, limit: int = 10) -> List[Dict]:
        try:
            fetch_limit = min(limit * 20, 500)

            def op():
                return (
                    self.supabase.table("memories")
                    .select("id, title, content, tags, updated_at")
                    .eq("user_id", self.user_id)
                    .is_("deleted_at", "null")
                    .limit(fetch_limit)
                    .execute()
                )

            result = self._retry_with_backoff(op)
            query_lower = query.lower()
            matches = [
                m for m in (result.data or [])
                if query_lower in m.get("title", "").lower()
                or query_lower in m.get("content", "").lower()
                or any(query_lower in t.lower() for t in m.get("tags", []))
            ]
            return matches[:limit]
        except Exception as e:
            logger.error("Basic search failed: %s", e)
            return []

    def semantic_search(self, embedding: List[float], limit: int = 10) -> List[Dict]:
        try:
            user_uuid = self._uuid(self.user_id)

            def op():
                return self.supabase.rpc(
                    "search_memories_semantic",
                    {"p_user_id": user_uuid, "p_embedding": embedding, "p_limit": limit},
                ).execute()

            result = self._retry_with_backoff(op)
            return result.data or []
        except Exception as e:
            logger.error("Semantic search failed: %s", e)
            return []

    # --- Agent Tasks ---

    def create_task(
        self,
        agent_name: str,
        task_type: str,
        input_data: Dict = None,
        priority: int = 0,
    ) -> Dict:
        insert_data = {
            "user_id": self.user_id,
            "agent_name": agent_name,
            "task_type": task_type,
            "input": input_data or {},
            "priority": priority,
            "status": "pending",
        }

        def op():
            return self.supabase.table("agent_tasks").insert(insert_data).execute()

        result = self._retry_with_backoff(op)
        logger.info("Created task: %s/%s", agent_name, task_type)
        return result.data[0]

    def claim_task(self, agent_name: str, task_type: str = None) -> Optional[TaskClaim]:
        try:
            user_uuid = self._uuid(self.user_id)

            def op():
                return self.supabase.rpc(
                    "claim_next_task",
                    {
                        "p_user_id": user_uuid,
                        "p_agent_name": agent_name,
                        "p_task_type": task_type,
                    },
                ).execute()

            result = self._retry_with_backoff(op)
            if not result.data:
                return None
            row = result.data[0] if isinstance(result.data, list) else result.data
            return TaskClaim(
                task_id=row["id"],
                agent_name=row["agent_name"],
                task_type=row["task_type"],
                input_data=row.get("input", {}),
                priority=row.get("priority", 0),
                max_retries=row.get("max_retries", 3),
                retry_count=row.get("retry_count", 0),
                claimed_at=datetime.now(timezone.utc).isoformat(),
            )
        except Exception as e:
            logger.error("Failed to claim task: %s", e)
            return None

    def complete_task(self, task_id: str, output: Dict = None, error: str = None) -> bool:
        now = datetime.now(timezone.utc).isoformat()
        update_data = {
            "completed_at": now,
        }
        if error:
            update_data["status"] = "failed"
            update_data["error"] = error
        else:
            update_data["status"] = "complete"
            update_data["output"] = output or {}

        def op():
            return self.supabase.table("agent_tasks").update(update_data).eq("id", task_id).eq("user_id", self.user_id).execute()

        try:
            self._retry_with_backoff(op)
            logger.info("Completed task: %s", task_id)
            return True
        except Exception as e:
            logger.error("Failed to complete task: %s", e)
            return False

    def get_tasks(self, agent_name: str = None, status: str = None, limit: int = 50, offset: int = 0) -> List[Dict]:
        query = self.supabase.table("agent_tasks").select("*").eq("user_id", self.user_id)
        if agent_name:
            query = query.eq("agent_name", agent_name)
        if status:
            query = query.eq("status", status)
        query = query.order("created_at", desc=True).range(offset, offset + limit - 1)

        def op():
            return query.execute()

        result = self._retry_with_backoff(op)
        return result.data or []

    def get_pending_tasks(self, agent_name: str = None, task_type: str = None, limit: int = 10) -> List[Dict]:
        query = (
            self.supabase.table("agent_tasks")
            .select("*")
            .eq("user_id", self.user_id)
            .eq("status", "pending")
        )
        if agent_name:
            query = query.eq("agent_name", agent_name)
        if task_type:
            query = query.eq("task_type", task_type)
        query = query.order("priority", desc=True).order("created_at").range(0, limit - 1)

        def op():
            return query.execute()

        result = self._retry_with_backoff(op)
        return result.data or []

    def reap_stale_tasks(self, stale_minutes: int = 30) -> int:
        """Mark tasks stuck in 'running' as failed.

        Called on startup with a service-role client (no user_id) to clean up
        tasks orphaned by a previous server crash. RLS is bypassed by the
        service-role key, so no user_id filter is applied.
        """
        from datetime import timedelta
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=stale_minutes)).isoformat()
        try:
            def op():
                return (
                    self.supabase.table("agent_tasks")
                    .update({
                        "status": "failed",
                        "error": f"Reaped on startup: no completion after {stale_minutes}m",
                        "completed_at": datetime.now(timezone.utc).isoformat(),
                    })
                    .eq("status", "running")
                    .lt("started_at", cutoff)
                    .execute()
                )
            result = self._retry_with_backoff(op)
            return len(result.data) if result.data else 0
        except Exception as e:
            logger.error("Failed to reap stale tasks: %s", e)
            return 0

    def get_task_stats(self) -> Dict:
        try:
            counts = {}
            for status in ("pending", "running", "complete", "failed", "cancelled"):
                res = self._retry_with_backoff(
                    lambda s=status: self.supabase.table("agent_tasks")
                    .select("id", count="exact")
                    .eq("user_id", self.user_id)
                    .eq("status", s)
                    .execute()
                )
                counts[status] = res.count or 0
            return counts
        except Exception as e:
            logger.error("Failed to get task stats: %s", e)
            return {}

    # --- Stats ---

    def get_stats(self) -> Dict:
        try:
            memories = self._retry_with_backoff(
                lambda: self.supabase.table("memories")
                .select("id", count="exact")
                .eq("user_id", self.user_id)
                .is_("deleted_at", "null")
                .execute()
            )
            collections = self._retry_with_backoff(
                lambda: self.supabase.table("collections")
                .select("id", count="exact")
                .eq("user_id", self.user_id)
                .execute()
            )
            sync_links = self._retry_with_backoff(
                lambda: self.supabase.table("sync_links")
                .select("id", count="exact")
                .eq("user_id", self.user_id)
                .execute()
            )
            return {
                "memories": memories.count or 0,
                "collections": collections.count or 0,
                "sync_links": sync_links.count or 0,
            }
        except Exception as e:
            logger.error("Failed to get stats: %s", e)
            return {"memories": 0, "collections": 0, "sync_links": 0}

    # --- Hub Model Methods ---

    def compute_content_hash(self, title: str, content: str, metadata: dict = None) -> str:
        payload = {
            "title": title or "",
            "content": content or "",
            "metadata": metadata or {},
        }
        normalized = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()

    def get_sync_link(self, provider: str, external_id: str, user_id: str = None) -> Optional[Dict]:
        uid = user_id or self.user_id
        try:
            def op():
                q = (
                    self.supabase.table("sync_links")
                    .select("*")
                    .eq("provider", provider)
                    .eq("external_id", external_id)
                )
                if uid:
                    q = q.eq("user_id", uid)
                return q.execute()

            response = self._retry_with_backoff(op)
            return response.data[0] if response.data else None
        except Exception as e:
            logger.warning("Error fetching sync link: %s", e)
            return None

    def create_sync_link(self, memory_id: str, provider: str, external_id: str, user_id: str = None, **kwargs) -> Dict:
        uid = user_id or self.user_id
        data = {
            "user_id": uid,
            "memory_id": memory_id,
            "provider": provider,
            "external_id": external_id,
            **kwargs,
        }

        def op():
            return self.supabase.table("sync_links").insert(data).execute()

        result = self._retry_with_backoff(op)
        return result.data[0]

    def update_sync_link(self, sync_link_id: str, user_id: str = None, **kwargs) -> Dict:
        uid = user_id or self.user_id

        def op():
            return self.supabase.table("sync_links").update(kwargs).eq("id", sync_link_id).eq("user_id", uid).execute()

        result = self._retry_with_backoff(op)
        return result.data[0]

    def upsert_memory_from_sync(
        self,
        *,
        provider: str,
        external_id: str,
        title: str,
        content: str,
        tags: List[str] = None,
        metadata: Dict = None,
        external_path: str = None,
        remote_updated_at: str = None,
        user_id: str = None,
    ) -> Dict:
        uid = user_id or self.user_id
        incoming_hash = self.compute_content_hash(title, content, metadata)
        existing_link = self.get_sync_link(provider, external_id, uid)

        if not existing_link:
            memory_data = {
                "user_id": uid,
                "title": title,
                "content": content,
                "content_plain": content,
                "tags": tags or [],
                "metadata": metadata or {},
                "content_hash": incoming_hash,
                "revision": 1,
                "status": "active",
                "source_preference": provider,
            }

            def insert_mem():
                return self.supabase.table("memories").insert(memory_data).execute()

            memory_response = self._retry_with_backoff(insert_mem)
            memory = memory_response.data[0]

            sync_link_data = {
                "last_synced_hash": incoming_hash,
                "last_synced_revision": 1,
                "last_synced_at": datetime.now(timezone.utc).isoformat(),
                "remote_updated_at": remote_updated_at,
            }
            if external_path:
                sync_link_data["external_path"] = external_path

            self.create_sync_link(memory["id"], provider, external_id, uid, **sync_link_data)
            self.log_memory_event(memory["id"], "created", "adapter", after_hash=incoming_hash, user_id=uid)
            self.log_memory_event(memory["id"], "synced", "adapter", after_hash=incoming_hash, user_id=uid)

            logger.info("Created new memory %s from %s:%s", memory["id"], provider, external_id)
            return {**memory, "action": "created"}

        else:
            memory_id = existing_link["memory_id"]
            last_synced_hash = existing_link.get("last_synced_hash")
            sync_link_id = existing_link.get("id")

            if incoming_hash == last_synced_hash:
                def fetch_mem():
                    return self.supabase.table("memories").select("*").eq("id", memory_id).execute()

                memory_response = self._retry_with_backoff(fetch_mem)
                logger.debug("No changes for %s:%s", provider, external_id)
                return {**memory_response.data[0], "action": "skipped"}

            def fetch_current():
                return self.supabase.table("memories").select("*").eq("id", memory_id).execute()

            memory_response = self._retry_with_backoff(fetch_current)
            current_memory = memory_response.data[0]
            current_hash = current_memory.get("content_hash")

            if current_hash != last_synced_hash and incoming_hash != last_synced_hash:
                self.create_conflict(
                    memory_id=memory_id,
                    provider_a="supabase",
                    provider_b=provider,
                    hash_a=current_hash,
                    hash_b=incoming_hash,
                    title_a=current_memory["title"],
                    title_b=title,
                    content_a=current_memory["content"],
                    content_b=content,
                    user_id=uid,
                )
                self.update_sync_link(sync_link_id, sync_state="conflicted")
                self.log_memory_event(
                    memory_id,
                    "conflict_detected",
                    "system",
                    payload={"provider": provider, "external_id": external_id},
                    sync_link_id=sync_link_id,
                    user_id=uid,
                )
                logger.warning("Conflict detected for memory %s", memory_id)
                return {**current_memory, "action": "conflict"}

            new_revision = (current_memory.get("revision", 1) or 1) + 1
            update_data = {
                "title": title,
                "content": content,
                "content_plain": content,
                "tags": tags or current_memory.get("tags", []),
                "metadata": metadata or current_memory.get("metadata", {}),
                "content_hash": incoming_hash,
                "revision": new_revision,
            }

            def update_mem():
                return self.supabase.table("memories").update(update_data).eq("id", memory_id).execute()

            self._retry_with_backoff(update_mem)

            self.update_sync_link(
                sync_link_id,
                last_synced_hash=incoming_hash,
                last_synced_revision=new_revision,
                last_synced_at=datetime.now(timezone.utc).isoformat(),
                remote_updated_at=remote_updated_at,
                sync_state="linked",
            )

            before_hash = current_hash
            self.log_memory_event(
                memory_id, "updated", "adapter",
                before_hash=before_hash, after_hash=incoming_hash,
                sync_link_id=sync_link_id, user_id=uid,
            )
            self.log_memory_event(
                memory_id, "synced", "adapter",
                after_hash=incoming_hash, sync_link_id=sync_link_id, user_id=uid,
            )

            logger.info("Updated memory %s from %s:%s", memory_id, provider, external_id)

            def fetch_updated():
                return self.supabase.table("memories").select("*").eq("id", memory_id).execute()

            memory_response = self._retry_with_backoff(fetch_updated)
            return {**memory_response.data[0], "action": "updated"}

    def log_memory_event(
        self,
        memory_id: str,
        event_type: str,
        actor_type: str,
        payload: Dict = None,
        sync_link_id: str = None,
        before_hash: str = None,
        after_hash: str = None,
        actor_id: str = None,
        user_id: str = None,
    ) -> None:
        uid = user_id or self.user_id
        try:
            insert_data = {
                "user_id": uid,
                "memory_id": memory_id,
                "sync_link_id": sync_link_id,
                "event_type": event_type,
                "actor_type": actor_type,
                "actor_id": actor_id,
                "payload": payload or {},
                "before_hash": before_hash,
                "after_hash": after_hash,
            }

            def op():
                return self.supabase.table("memory_events").insert(insert_data).execute()

            self._retry_with_backoff(op)
        except Exception as e:
            logger.warning("Failed to log memory event: %s", e)

    def create_conflict(
        self,
        memory_id: str,
        provider_a: str,
        provider_b: str,
        hash_a: str,
        hash_b: str,
        title_a: str,
        title_b: str,
        content_a: str,
        content_b: str,
        user_id: str = None,
    ) -> Dict:
        uid = user_id or self.user_id
        insert_data = {
            "user_id": uid,
            "memory_id": memory_id,
            "provider_a": provider_a,
            "provider_b": provider_b,
            "hash_a": hash_a,
            "hash_b": hash_b,
            "title_a": title_a,
            "title_b": title_b,
            "content_a": content_a,
            "content_b": content_b,
            "resolution_status": "open",
        }

        def op():
            return self.supabase.table("sync_conflicts").insert(insert_data).execute()

        result = self._retry_with_backoff(op)
        return result.data[0]

    def get_conflicts(self, status: str = None, limit: int = 50) -> List[Dict]:
        query = self.supabase.table("sync_conflicts").select("*").eq("user_id", self.user_id)
        if status:
            query = query.eq("resolution_status", status)
        query = query.order("created_at", desc=True).limit(limit)

        def op():
            return query.execute()

        result = self._retry_with_backoff(op)
        return result.data or []

    def get_conflict(self, conflict_id: str) -> Optional[Dict]:
        def op():
            return (
                self.supabase.table("sync_conflicts")
                .select("*")
                .eq("id", conflict_id)
                .eq("user_id", self.user_id)
                .limit(1)
                .execute()
            )

        result = self._retry_with_backoff(op)
        data = result.data or []
        return data[0] if data else None

    def resolve_conflict(
        self,
        conflict_id: str,
        strategy: str,
        resolved_content: str = None,
    ) -> Optional[Dict]:
        now = datetime.now(timezone.utc).isoformat()
        update_data = {
            "resolution_status": "resolved",
            "resolution_strategy": strategy,
            "resolved_content": resolved_content,
            "resolved_at": now,
        }

        def op():
            return self.supabase.table("sync_conflicts").update(update_data).eq("id", conflict_id).eq("user_id", self.user_id).execute()

        try:
            result = self._retry_with_backoff(op)
            logger.info("Resolved conflict %s via %s", conflict_id, strategy)
            return result.data[0] if result.data else None
        except Exception as e:
            logger.error("Failed to resolve conflict: %s", e)
            return None

    def get_all_sync_links(self, provider: str = None, user_id: str = None) -> List[Dict]:
        uid = user_id or self.user_id
        query = self.supabase.table("sync_links").select("*").eq("user_id", uid)
        if provider:
            query = query.eq("provider", provider)

        def op():
            return query.execute()

        response = self._retry_with_backoff(op)
        return response.data or []

    def get_memory_by_sync_link(self, provider: str, external_id: str, user_id: str = None) -> Optional[Dict]:
        link = self.get_sync_link(provider, external_id, user_id)
        if not link:
            return None

        def op():
            return self.supabase.table("memories").select("*").eq("id", link["memory_id"]).execute()

        memory_response = self._retry_with_backoff(op)
        return memory_response.data[0] if memory_response.data else None

    def get_events(self, memory_id: str = None, limit: int = 50) -> List[Dict]:
        query = self.supabase.table("memory_events").select("*").eq("user_id", self.user_id)
        if memory_id:
            query = query.eq("memory_id", memory_id)
        query = query.order("created_at", desc=True).limit(limit)

        def op():
            return query.execute()

        result = self._retry_with_backoff(op)
        return result.data or []


def create_memory_client(
    supabase_url: str,
    supabase_key: str,
    user_id: str = None,
    config: ClientConfig = None,
    user_token: str = None,
) -> MemoryClient:
    """Create a MemoryClient, optionally authenticated as a specific user via their JWT.

    When user_token is provided, the client's Supabase connection is authenticated
    with that token so that RLS policies enforce user isolation. When omitted, the
    client uses supabase_key directly (service-role, bypassing RLS).
    """
    client = MemoryClient(supabase_url, supabase_key, user_id, config)
    if user_token:
        client.set_user_token(supabase_url, user_token)
    return client