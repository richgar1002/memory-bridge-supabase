"""
Task Queue Manager for Agent Orchestration
Provides a Supabase-backed task queue with claiming, retry, and completion tracking.
Designed to be the spine between Discord (interface) and agent workers (email, browser, bridge).
"""

import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Callable, Dict, List, Optional

from client import MemoryClient, ClientConfig

logger = logging.getLogger(__name__)


class TaskStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETE = "complete"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass
class Task:
    id: str
    user_id: str
    agent_name: str
    task_type: str
    status: str
    priority: int
    input_data: Dict
    output: Optional[Dict]
    error: Optional[str]
    max_retries: int
    retry_count: int
    created_at: str
    started_at: Optional[str]
    completed_at: Optional[str]


class TaskQueue:

    def __init__(self, client: MemoryClient, poll_interval: float = 5.0):
        self.client = client
        self.poll_interval = poll_interval
        self._handlers: Dict[str, Callable] = {}
        self._running = False

    def register_handler(self, task_type: str, handler: Callable[[Task], Dict]) -> None:
        self._handlers[task_type] = handler
        logger.info("Registered handler for task type: %s", task_type)

    def submit(
        self,
        agent_name: str,
        task_type: str,
        input_data: Dict = None,
        priority: int = 0,
    ) -> Task:
        row = self.client.create_task(
            agent_name=agent_name,
            task_type=task_type,
            input_data=input_data or {},
            priority=priority,
        )
        logger.info("Submitted task %s: %s/%s", row["id"], agent_name, task_type)
        return Task(
            id=row["id"],
            user_id=row["user_id"],
            agent_name=row["agent_name"],
            task_type=row["task_type"],
            status=row["status"],
            priority=row.get("priority", 0),
            input_data=row.get("input", {}),
            output=row.get("output"),
            error=row.get("error"),
            max_retries=row.get("max_retries", 3),
            retry_count=row.get("retry_count", 0),
            created_at=row.get("created_at", ""),
            started_at=row.get("started_at"),
            completed_at=row.get("completed_at"),
        )

    def claim(self, agent_name: str, task_type: str = None) -> Optional[Task]:
        claimed = self.client.claim_task(agent_name=agent_name, task_type=task_type)
        if not claimed:
            return None

        # Build Task directly from the claimed data; do not query running tasks again
        # because that lookup is not scoped to the specific claimed task.
        # priority, max_retries, and retry_count are now returned by the RPC with real values.
        logger.info("Claimed task %s: %s", claimed.task_id, claimed.task_type)
        return Task(
            id=claimed.task_id,
            user_id=self.client.user_id,
            agent_name=claimed.agent_name,
            task_type=claimed.task_type,
            status="running",
            priority=claimed.priority,
            input_data=claimed.input_data,
            output=None,
            error=None,
            max_retries=claimed.max_retries,
            retry_count=claimed.retry_count,
            created_at=claimed.claimed_at,
            started_at=claimed.claimed_at,
            completed_at=None,
        )

    def complete(self, task_id: str, output: Dict = None) -> bool:
        success = self.client.complete_task(task_id, output=output)
        if success:
            logger.info("Completed task: %s", task_id)
        return success

    def fail(self, task_id: str, error: str) -> bool:
        success = self.client.complete_task(task_id, error=error)
        if success:
            logger.warning("Failed task: %s - %s", task_id, error)
        return success

    def process_one(self, agent_name: str, task_type: str = None) -> Optional[Task]:
        task = self.claim(agent_name, task_type=task_type)
        if not task:
            return None

        handler = self._handlers.get(task.task_type)
        if not handler:
            self.fail(task.id, f"No handler registered for task type: {task.task_type}")
            return task

        try:
            result = handler(task)
            self.complete(task.id, output=result)
            return task
        except Exception as e:
            logger.error("Task %s handler failed: %s", task.id, e)
            self.fail(task.id, str(e))
            return task

    def run(self, agent_name: str, task_type: str = None) -> None:
        self._running = True
        logger.info("Task queue runner started for agent: %s", agent_name)

        while self._running:
            try:
                processed = self.process_one(agent_name, task_type=task_type)
                if not processed:
                    time.sleep(self.poll_interval)
            except KeyboardInterrupt:
                logger.info("Task queue runner interrupted, stopping")
                self._running = False
            except Exception as e:
                logger.error("Task queue runner error: %s", e)
                time.sleep(self.poll_interval)

        logger.info("Task queue runner stopped")

    def stop(self) -> None:
        self._running = False


class DiscordBridge:

    def __init__(self, task_queue: TaskQueue, discord_token: str = None, channel_id: str = None):
        self.task_queue = task_queue
        self.discord_token = discord_token
        self.channel_id = channel_id

    def notify_task_created(self, task: Task) -> None:
        logger.info("[Discord] Task created: %s/%s - %s", task.agent_name, task.task_type, task.id)

    def notify_task_complete(self, task: Task) -> None:
        logger.info("[Discord] Task complete: %s - %s", task.id, task.task_type)

    def notify_task_failed(self, task: Task) -> None:
        logger.warning("[Discord] Task failed: %s - %s", task.id, task.task_type)

    def notify_conflict(self, conflict_id: str, provider_a: str, provider_b: str) -> None:
        logger.warning("[Discord] Sync conflict detected (%s vs %s): %s", provider_a, provider_b, conflict_id)

    def create_task_from_command(self, command: str, args: Dict = None) -> Task:
        parts = command.strip().split(maxsplit=1)
        action = parts[0].lower()
        rest = parts[1] if len(parts) > 1 else ""

        task_map = {
            "sync_obsidian": ("bridge", "sync_obsidian", {"vault_path": rest}),
            "sync_notion": ("bridge", "sync_notion", {"database_id": rest}),
            "check_email": ("email", "check_email", {}),
            "research": ("browser", "research", {"query": rest}),
            "summarize": ("bridge", "summarize", {"memory_id": rest}),
        }

        agent_name, task_type, input_data = task_map.get(action, ("bridge", action, {"raw": rest}))
        if args:
            input_data.update(args)

        return self.task_queue.submit(agent_name, task_type, input_data)