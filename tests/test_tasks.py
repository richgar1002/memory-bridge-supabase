"""Tests for task queue module."""

import pytest
from unittest.mock import MagicMock, patch
from tasks import TaskQueue, Task, TaskStatus, DiscordBridge


class TestTaskQueue:

    @pytest.fixture
    def mock_client(self):
        client = MagicMock()
        client.user_id = "test-user"
        return client

    @pytest.fixture
    def task_queue(self, mock_client):
        return TaskQueue(mock_client, poll_interval=0.1)

    def test_register_handler(self, task_queue):
        handler = lambda task: {"result": "done"}
        task_queue.register_handler("sync_obsidian", handler)
        assert "sync_obsidian" in task_queue._handlers

    def test_submit_task(self, task_queue, mock_client):
        mock_client.create_task.return_value = {
            "id": "task-1",
            "user_id": "test-user",
            "agent_name": "bridge",
            "task_type": "sync_obsidian",
            "status": "pending",
            "priority": 0,
            "input": {},
            "max_retries": 3,
            "retry_count": 0,
            "created_at": "2024-01-01T00:00:00Z",
        }
        task = task_queue.submit("bridge", "sync_obsidian")
        assert task.agent_name == "bridge"
        assert task.task_type == "sync_obsidian"

    def test_complete_task(self, task_queue, mock_client):
        mock_client.complete_task.return_value = True
        result = task_queue.complete("task-1", output={"result": "done"})
        assert result is True

    def test_fail_task(self, task_queue, mock_client):
        mock_client.complete_task.return_value = True
        result = task_queue.fail("task-1", error="something went wrong")
        assert result is True

    def test_process_one_with_handler(self, task_queue, mock_client):
        mock_client.claim_task.return_value = MagicMock(
            task_id="task-1",
            agent_name="bridge",
            task_type="sync_obsidian",
            input_data={},
        )
        mock_client.get_tasks.return_value = [
            {"id": "task-1", "task_type": "sync_obsidian", "status": "running"}
        ]
        mock_client.complete_task.return_value = True

        handler = MagicMock(return_value={"result": "done"})
        task_queue.register_handler("sync_obsidian", handler)

        task = task_queue.process_one("bridge")
        assert task is not None

    def test_process_one_no_pending(self, task_queue, mock_client):
        mock_client.claim_task.return_value = None
        task = task_queue.process_one("bridge")
        assert task is None


class TestDiscordBridge:

    @pytest.fixture
    def mock_queue(self):
        queue = MagicMock(spec=TaskQueue)
        queue.submit.return_value = Task(
            id="task-1",
            user_id="test-user",
            agent_name="bridge",
            task_type="sync_obsidian",
            status="pending",
            priority=0,
            input_data={},
            output=None,
            error=None,
            max_retries=3,
            retry_count=0,
            created_at="2024-01-01T00:00:00Z",
            started_at=None,
            completed_at=None,
        )
        return queue

    @pytest.fixture
    def bridge(self, mock_queue):
        return DiscordBridge(mock_queue)

    def test_create_task_from_sync_command(self, bridge, mock_queue):
        task = bridge.create_task_from_command("sync_obsidian /path/to/vault")
        assert task.agent_name == "bridge"
        assert task.task_type == "sync_obsidian"
        mock_queue.submit.assert_called_once()

    def test_create_task_from_research_command(self, bridge, mock_queue):
        task = bridge.create_task_from_command("research AI agents")
        assert task.agent_name == "browser"
        assert task.task_type == "research"
        mock_queue.submit.assert_called_once()

    def test_create_task_from_unknown_command(self, bridge, mock_queue):
        task = bridge.create_task_from_command("custom_action data")
        assert task.task_type == "custom_action"