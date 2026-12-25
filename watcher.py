"""
Obsidian Vault Filesystem Watcher
Watches for changes in real-time instead of requiring batch sync calls.
Uses watchdog for filesystem events and debouncing to avoid rapid-fire syncs.
"""

import hashlib
import logging
import time
from pathlib import Path
from typing import Callable, Dict, Optional, Set

from client import MemoryClient

logger = logging.getLogger(__name__)

DEBOUNCE_SECONDS = 2.0
COOLDOWN_SECONDS = 5.0


class VaultWatcher:
    def __init__(
        self,
        vault_path: str,
        memory_client: MemoryClient,
        on_sync_callback: Optional[Callable] = None,
        debounce: float = DEBOUNCE_SECONDS,
    ):
        try:
            from watchdog.observers import Observer
            from watchdog.events import FileSystemEventHandler, FileSystemEvent
        except ImportError:
            raise ImportError(
                "watchdog is required for filesystem watching. "
                "Install it with: pip install watchdog"
            )

        self.vault_path = Path(vault_path)
        self.memory_client = memory_client
        self.on_sync_callback = on_sync_callback
        self.debounce = debounce

        self._observer = Observer()
        self._handler = self._VaultEventHandler(self)
        self._file_hashes: Dict[str, str] = {}
        self._pending: Set[str] = set()
        self._last_sync_time: float = 0.0
        self._running = False

        self._load_existing_hashes()

    def _load_existing_hashes(self) -> None:
        try:
            links = self.memory_client.get_all_sync_links(provider="obsidian")
            for link in links:
                ext_id = link.get("external_id", "")
                last_hash = link.get("last_synced_hash", "")
                if ext_id and last_hash:
                    self._file_hashes[ext_id] = last_hash
            logger.info("Loaded %d existing sync link hashes", len(links))
        except Exception as e:
            logger.warning("Could not load existing hashes: %s", e)

    def _should_skip(self, file_path: Path) -> bool:
        if not file_path.suffix.lower() == ".md":
            return True
        parts = file_path.relative_to(self.vault_path).parts
        if any(part.startswith(".") for part in parts):
            return True
        if any(part.lower() == "templates" for part in parts):
            return True
        return False

    def _compute_file_hash(self, file_path: Path) -> str:
        try:
            content = file_path.read_text(encoding="utf-8")
            return hashlib.sha256(content.encode("utf-8")).hexdigest()
        except Exception as e:
            logger.error("Error hashing %s: %s", file_path, e)
            return ""

    def handle_file_event(self, src_path: str, event_type: str) -> None:
        file_path = Path(src_path)
        if self._should_skip(file_path):
            return

        rel_path = str(file_path.relative_to(self.vault_path)).replace("\\", "/")

        # Handle deletions before attempting to read the file
        if event_type == "deleted":
            if rel_path in self._file_hashes:
                del self._file_hashes[rel_path]
            self._pending.add(rel_path)
            logger.info("File deleted: %s", rel_path)
            return

        # For created/modified, compute hash to detect actual changes
        current_hash = self._compute_file_hash(file_path)
        if not current_hash:
            return

        previous_hash = self._file_hashes.get(rel_path)
        if previous_hash == current_hash:
            return

        self._file_hashes[rel_path] = current_hash
        self._pending.add(rel_path)
        logger.info("File %s: %s (hash changed)", event_type, rel_path)

    def flush_pending(self) -> Dict:
        if not self._pending:
            return {"synced": 0, "status": "no_changes"}

        now = time.time()
        if now - self._last_sync_time < COOLDOWN_SECONDS:
            logger.debug("Sync cooldown, waiting...")
            return {"synced": 0, "status": "cooldown"}

        try:
            from obsidian_sync import create_obsidian_sync, SyncDirection
            sync = create_obsidian_sync(
                vault_path=str(self.vault_path),
                memory_client=self.memory_client,
                direction=SyncDirection.OBSIDIAN_TO_SUPABASE,
            )
            result = sync.sync_to_supabase()
            self._last_sync_time = time.time()

            if self.on_sync_callback:
                self.on_sync_callback(result)

            self._pending.clear()
            logger.info("Flushed pending changes: created=%d, updated=%d", result.created, result.updated)
            return {
                "synced": result.synced,
                "created": result.created,
                "updated": result.updated,
                "status": result.status.value,
            }
        except Exception as e:
            logger.error("Flush sync failed: %s", e)
            return {"synced": 0, "status": "error", "error": str(e)}

    def start(self) -> None:
        self._running = True
        self._observer.schedule(self._handler, str(self.vault_path), recursive=True)
        self._observer.daemon = True
        self._observer.start()
        logger.info("Vault watcher started on: %s", self.vault_path)

    def stop(self) -> None:
        self._running = False
        self._observer.stop()
        self._observer.join(timeout=5)
        logger.info("Vault watcher stopped")

    class _VaultEventHandler:
        def __init__(self, watcher):
            self.watcher = watcher
            self._debounce_timers: Dict[str, float] = {}

        def dispatch(self, event):
            if event.is_directory:
                return
            src_path = getattr(event, "src_path", "")
            if not src_path:
                return

            now = time.time()
            last = self._debounce_timers.get(src_path, 0)
            if now - last < self.watcher.debounce:
                return
            self._debounce_timers[src_path] = now

            event_type = "modified"
            if hasattr(event, "event_type"):
                event_type = event.event_type
                if event_type == "created":
                    event_type = "created"
                elif event_type == "deleted":
                    event_type = "deleted"
                else:
                    event_type = "modified"

            self.watcher.handle_file_event(src_path, event_type)


def create_vault_watcher(
    vault_path: str,
    memory_client: MemoryClient,
    on_sync_callback: Optional[Callable] = None,
    debounce: float = DEBOUNCE_SECONDS,
) -> VaultWatcher:
    return VaultWatcher(
        vault_path=vault_path,
        memory_client=memory_client,
        on_sync_callback=on_sync_callback,
        debounce=debounce,
    )


def main() -> None:
    """CLI entrypoint: continuously watch an Obsidian vault and sync changes to Supabase.

    Required env vars:
      SUPABASE_URL, SUPABASE_SERVICE_KEY, OBSIDIAN_VAULT_PATH, MEMORY_BRIDGE_USER_ID

    Optional env vars:
      WATCH_DEBOUNCE          seconds between event and sync trigger (default 2.0)
      WATCH_FLUSH_INTERVAL    polling interval for flush loop in seconds (default 10.0)
    """
    import os
    import sys
    import time
    from client import create_memory_client

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )

    missing = [v for v in ("SUPABASE_URL", "SUPABASE_SERVICE_KEY", "OBSIDIAN_VAULT_PATH", "MEMORY_BRIDGE_USER_ID") if not os.getenv(v)]
    if missing:
        logger.error("Missing required env vars: %s", ", ".join(missing))
        sys.exit(1)

    supabase_url = os.environ["SUPABASE_URL"]
    supabase_key = os.environ["SUPABASE_SERVICE_KEY"]
    vault_path = os.environ["OBSIDIAN_VAULT_PATH"]
    user_id = os.environ["MEMORY_BRIDGE_USER_ID"]
    debounce = float(os.getenv("WATCH_DEBOUNCE", str(DEBOUNCE_SECONDS)))
    flush_interval = float(os.getenv("WATCH_FLUSH_INTERVAL", "10.0"))

    memory_client = create_memory_client(supabase_url, supabase_key, user_id)
    watcher = create_vault_watcher(vault_path, memory_client, debounce=debounce)
    watcher.start()

    logger.info("Watching vault at %s for user %s (flush every %.1fs)", vault_path, user_id, flush_interval)

    try:
        while True:
            time.sleep(flush_interval)
            result = watcher.flush_pending()
            if result.get("status") not in ("no_changes", "cooldown"):
                logger.info("Sync result: %s", result)
    except KeyboardInterrupt:
        logger.info("Shutting down...")
    finally:
        watcher.stop()