"""Regression tests for task queue behavior.

These tests verify the queue fixes from the remediation passes:
1. claim() returns the exact claimed task, not the first running task
2. agent-specific claiming filters by agent_name
3. process_one() handles handler success/failure correctly
4. retry_count semantics: tracks claim count, not traditional retries
"""

import pytest
from unittest.mock import MagicMock
from tasks import TaskQueue, Task, TaskStatus


class TestTaskQueueClaimBehavior:
    """Regression: claim() must return the exact claimed task, not query running tasks."""

    @pytest.fixture
    def mock_client(self):
        return MagicMock()

    @pytest.fixture
    def queue(self, mock_client):
        return TaskQueue(mock_client, poll_interval=0.1)

    def test_claim_returns_claimed_task_not_running_query(self, queue, mock_client):
        """claim() must build Task directly from the RPC response, not from a
        separate get_tasks() call that could return a different running task."""
        mock_client.claim_task.return_value = MagicMock(
            task_id="task-claimed-by-this-call",
            agent_name="bridge",
            task_type="sync_obsidian",
            input_data={"vault": "/path"},
            claimed_at="2024-01-01T00:00:00Z",
        )
        # Simulate another running task that should NOT be returned
        mock_client.get_tasks.return_value = [
            {
                "id": "task-some-other-running",
                "user_id": "test-user",
                "agent_name": "bridge",
                "task_type": "sync_obsidian",
                "status": "running",
                "priority": 0,
                "input": {},
                "output": None,
                "error": None,
                "max_retries": 3,
                "retry_count": 5,
                "created_at": "2024-01-01T00:00:00Z",
            }
        ]

        task = queue.claim("bridge")

        assert task is not None
        # The task returned must be the one from claim_task, not from get_tasks
        assert task.id == "task-claimed-by-this-call"
        # If it incorrectly used get_tasks, it would return "task-some-other-running"
        mock_client.get_tasks.assert_not_called()

    def test_claim_returns_exact_agent_task(self, queue, mock_client):
        """claim() filtered by agent_name must return a task for that agent only."""
        mock_client.claim_task.return_value = MagicMock(
            task_id="task-agent-bridge",
            agent_name="bridge",
            task_type="sync_obsidian",
            input_data={},
            claimed_at="2024-01-01T00:00:00Z",
        )

        task = queue.claim("bridge")

        assert task is not None
        assert task.agent_name == "bridge"
        assert task.task_type == "sync_obsidian"
        mock_client.claim_task.assert_called_once_with(agent_name="bridge", task_type=None)

    def test_claim_none_when_no_pending_tasks(self, queue, mock_client):
        """claim() must return None when no pending tasks are available."""
        mock_client.claim_task.return_value = None

        task = queue.claim("bridge")

        assert task is None


class TestTaskQueueAgentSpecificClaiming:
    """Regression: claim_next_task RPC must filter by p_agent_name."""

    @pytest.fixture
    def mock_client(self):
        return MagicMock()

    @pytest.fixture
    def queue(self, mock_client):
        return TaskQueue(mock_client, poll_interval=0.1)

    def test_claim_with_task_type_filter(self, queue, mock_client):
        """claim() with task_type must pass it through to claim_task RPC."""
        mock_client.claim_task.return_value = MagicMock(
            task_id="task-1",
            agent_name="browser",
            task_type="research",
            input_data={"query": "AI agents"},
            claimed_at="2024-01-01T00:00:00Z",
        )

        task = queue.claim("browser", task_type="research")

        assert task is not None
        mock_client.claim_task.assert_called_once_with(agent_name="browser", task_type="research")

    def test_claim_task_sets_status_to_running(self, queue, mock_client):
        """A claimed task must have status='running'."""
        mock_client.claim_task.return_value = MagicMock(
            task_id="task-1",
            agent_name="bridge",
            task_type="sync_obsidian",
            input_data={},
            claimed_at="2024-01-01T00:00:00Z",
        )

        task = queue.claim("bridge")

        assert task.status == "running"


class TestTaskQueueProcessOne:
    """Regression: process_one() must handle handler success/failure correctly."""

    @pytest.fixture
    def mock_client(self):
        client = MagicMock()
        client.user_id = "test-user"
        return client

    @pytest.fixture
    def queue(self, mock_client):
        return TaskQueue(mock_client, poll_interval=0.1)

    def test_process_one_success_calls_complete(self, queue, mock_client):
        """On handler success, process_one() must call complete_task."""
        mock_client.claim_task.return_value = MagicMock(
            task_id="task-1",
            agent_name="bridge",
            task_type="sync_obsidian",
            input_data={},
            claimed_at="2024-01-01T00:00:00Z",
        )
        mock_client.complete_task.return_value = True

        queue.register_handler("sync_obsidian", lambda t: {"result": "ok"})
        task = queue.process_one("bridge")

        assert task is not None
        mock_client.complete_task.assert_called_once_with("task-1", output={"result": "ok"})

    def test_process_one_handler_failure_calls_fail(self, queue, mock_client):
        """On handler exception, process_one() must call complete_task with error."""
        mock_client.claim_task.return_value = MagicMock(
            task_id="task-1",
            agent_name="bridge",
            task_type="sync_obsidian",
            input_data={},
            claimed_at="2024-01-01T00:00:00Z",
        )
        mock_client.complete_task.return_value = True

        def failing_handler(t):
            raise RuntimeError("handler exploded")

        queue.register_handler("sync_obsidian", failing_handler)
        task = queue.process_one("bridge")

        assert task is not None
        mock_client.complete_task.assert_called_once()
        call_args = mock_client.complete_task.call_args
        assert call_args[0][0] == "task-1"
        assert call_args[1]["error"] == "handler exploded"

    def test_process_one_no_handler_fails_task(self, queue, mock_client):
        """If no handler is registered, process_one() must fail the task."""
        mock_client.claim_task.return_value = MagicMock(
            task_id="task-1",
            agent_name="bridge",
            task_type="unknown_type",
            input_data={},
            claimed_at="2024-01-01T00:00:00Z",
        )
        mock_client.complete_task.return_value = True

        task = queue.process_one("bridge")

        assert task is not None
        # Should have called complete_task with error about missing handler
        call_args = mock_client.complete_task.call_args
        assert "No handler registered" in call_args[1]["error"]


class TestRetryCountSemantics:
    """Regression: retry_count reflects claim count, not traditional retries."""

    @pytest.fixture
    def mock_client(self):
        client = MagicMock()
        client.user_id = "test-user"
        return client

    @pytest.fixture
    def queue(self, mock_client):
        return TaskQueue(mock_client, poll_interval=0.1)

    def test_claim_task_does_not_invent_retry_count(self, queue, mock_client):
        """Task built from claim response must use real metadata from RPC.

        The retry_count is the claim count as maintained by the database
        (incremented each time the task is claimed). It is no longer
        hard-coded to 0.
        """
        mock_client.claim_task.return_value = MagicMock(
            task_id="task-1",
            agent_name="bridge",
            task_type="sync_obsidian",
            input_data={},
            priority=2,
            max_retries=3,
            retry_count=2,
            claimed_at="2024-01-01T00:00:00Z",
        )

        task = queue.claim("bridge")

        # retry_count is now the real DB value (had been hard-coded to 0 before)
        assert task.retry_count == 2
        assert task.priority == 2
        assert task.max_retries == 3


class TestSubmitTask:
    """Regression: submit() must return a Task with correct fields."""

    @pytest.fixture
    def mock_client(self):
        client = MagicMock()
        client.user_id = "test-user"
        return client

    @pytest.fixture
    def queue(self, mock_client):
        return TaskQueue(mock_client, poll_interval=0.1)

    def test_submit_returns_task(self, queue, mock_client):
        """submit() must return a Task object (not a raw dict)."""
        mock_client.create_task.return_value = {
            "id": "task-new",
            "user_id": "test-user",
            "agent_name": "bridge",
            "task_type": "sync_obsidian",
            "status": "pending",
            "priority": 0,
            "input": {"vault": "/path"},
            "output": None,
            "error": None,
            "max_retries": 3,
            "retry_count": 0,
            "created_at": "2024-01-01T00:00:00Z",
        }

        task = queue.submit("bridge", "sync_obsidian", {"vault": "/path"})

        assert isinstance(task, Task)
        assert task.id == "task-new"
        assert task.agent_name == "bridge"
        assert task.status == "pending"
