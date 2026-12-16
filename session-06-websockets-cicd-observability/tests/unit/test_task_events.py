"""Task domain events: emitted after commit, never on rollback."""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from app.events import publisher
from app.events.publisher import (
    TASK_EVENTS_CHANNEL,
    TASK_EVENTS_STREAM,
    publish_task_event,
)
from app.events.schemas import TaskEvent, TaskEventData, TaskEventType
from app.models.task import TaskStatus
from app.schemas.task import TaskAssignRequest, TaskStatusUpdate, TaskStatusValue
from app.services import task_service
from app.services.task_service import TaskService


def _task(status: TaskStatus = TaskStatus.TODO) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        revision=2,
        status=status,
        project_id=uuid.uuid4(),
        assigned_to=None,
        title="t",
    )


def _db(calls: list[str]) -> SimpleNamespace:
    """Fake session; records commits and staged outbox rows in ``calls``."""

    async def commit():
        calls.append("commit")

    def add(row):
        calls.append(f"stage:{row.topic}")

    return SimpleNamespace(
        add=add,
        execute=AsyncMock(),
        flush=AsyncMock(),
        commit=AsyncMock(side_effect=commit),
        rollback=AsyncMock(),
        refresh=AsyncMock(),
    )


def _actor() -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), role="admin", name="Ada")


@pytest.fixture
def events(monkeypatch):
    """Capture published events instead of sending them to Redis."""
    sent: list[TaskEvent] = []
    calls: list[str] = []

    async def fake_publish(event):
        calls.append("publish")
        sent.append(event)
        return True

    monkeypatch.setattr(task_service, "publish_task_event", fake_publish)
    return sent, calls


@pytest.fixture
def status_repos(monkeypatch):
    def patch(task):
        monkeypatch.setattr(
            task_service.TaskRepository, "get_by_id", AsyncMock(return_value=task)
        )
        monkeypatch.setattr(TaskService, "_ensure_can_change_status", AsyncMock())
        for owner, name in (
            (task_service.TaskRepository, "stage_update_status"),
            (task_service.TaskRepository, "add_status_history"),
            (task_service.ActivityLogRepository, "stage_create"),
        ):
            monkeypatch.setattr(owner, name, lambda *a, **k: None)  # noqa: ARG005

    return patch


@pytest.fixture
def assign_repos(monkeypatch):
    def patch(task):
        monkeypatch.setattr(
            task_service.TaskRepository, "get_by_id", AsyncMock(return_value=task)
        )
        monkeypatch.setattr(task_service, "require_project_manager", AsyncMock())
        monkeypatch.setattr(
            task_service,
            "_ensure_assignee_in_project",
            AsyncMock(return_value=SimpleNamespace(name="Bob")),
        )
        for owner, name in (
            (task_service.TaskRepository, "stage_task_assignment"),
            (task_service.TaskRepository, "add_status_history"),
            (task_service.ActivityLogRepository, "stage_create"),
        ):
            monkeypatch.setattr(owner, name, lambda *a, **k: object())  # noqa: ARG005
        monkeypatch.setattr(
            task_service.TaskRepository,
            "add_assignment_history",
            lambda *a, **k: SimpleNamespace(id=history_id),  # noqa: ARG005
        )

    history_id = uuid.uuid4()
    patch.history_id = history_id  # type: ignore[attr-defined]

    return patch


@pytest.mark.asyncio
async def test_status_change_emits_event_after_commit(events, status_repos):
    sent, calls = events
    task, actor = _task(TaskStatus.TODO), _actor()
    status_repos(task)

    await TaskService.update_task_status(
        _db(calls),
        task.id,
        TaskStatusUpdate(status=TaskStatusValue.IN_PROGRESS, comment="Starting now"),
        actor,
    )

    # Outbox row staged in the transaction; sent after it; then marked sent.
    assert calls == ["stage:task_event", "commit", "publish", "commit"]
    [event] = sent
    assert event.type == TaskEventType.STATUS_CHANGED
    assert (event.actor_id, event.task_id, event.project_id) == (
        actor.id,
        task.id,
        task.project_id,
    )
    assert event.data.from_status == "todo"
    assert event.data.to_status == "in_progress"
    assert event.data.assignee_id is None
    assert event.data.comment == "Starting now"
    assert event.task_revision == 2
    assert event.version == 1


@pytest.mark.asyncio
async def test_same_status_emits_nothing(events, status_repos):
    sent, calls = events
    task = _task(TaskStatus.IN_PROGRESS)
    status_repos(task)

    await TaskService.update_task_status(
        _db(calls),
        task.id,
        TaskStatusUpdate(status=TaskStatusValue.IN_PROGRESS),
        _actor(),
    )
    assert sent == []


@pytest.mark.asyncio
async def test_status_change_rollback_emits_nothing(events, status_repos):
    sent, calls = events
    task = _task(TaskStatus.TODO)
    status_repos(task)
    db = _db(calls)
    db.commit = AsyncMock(side_effect=RuntimeError("commit failed"))

    with pytest.raises(RuntimeError):
        await TaskService.update_task_status(
            db, task.id, TaskStatusUpdate(status=TaskStatusValue.IN_PROGRESS), _actor()
        )
    db.rollback.assert_awaited_once()
    assert sent == []


@pytest.fixture
def enqueue_calls(events, monkeypatch):
    """Record notification enqueues in the same call log as commit/publish."""
    _sent, calls = events
    queued: list[uuid.UUID] = []

    async def fake_enqueue(history_id):
        calls.append("enqueue")
        queued.append(history_id)
        return True

    monkeypatch.setattr(task_service, "enqueue_assignment_notification", fake_enqueue)
    return queued


@pytest.mark.asyncio
async def test_assign_emits_event_after_commit(events, assign_repos, enqueue_calls):
    sent, calls = events
    task, actor, assignee = _task(TaskStatus.TODO), _actor(), uuid.uuid4()
    assign_repos(task)

    *_, queued_flag = await TaskService.assign_task(
        _db(calls), task.id, TaskAssignRequest(assignee_id=assignee), actor
    )

    # The notification job is queued only after the commit (S5-09)
    assert calls == [
        "stage:assignment_notification",
        "stage:task_event",
        "commit",
        "publish",
        "enqueue",
        "commit",
    ]
    assert enqueue_calls == [assign_repos.history_id]
    assert queued_flag is True
    [event] = sent
    assert event.type == TaskEventType.ASSIGNED
    assert event.actor_id == actor.id
    assert event.task_id == task.id
    assert event.data.assignee_id == assignee
    assert event.data.from_status is None
    assert event.data.to_status is None
    assert event.task_revision == 2


@pytest.mark.asyncio
async def test_assign_with_status_change_includes_statuses(events, assign_repos):
    sent, calls = events
    task = _task(TaskStatus.TODO)
    assign_repos(task)

    await TaskService.assign_task(
        _db(calls),
        task.id,
        TaskAssignRequest(
            assignee_id=uuid.uuid4(), new_status=TaskStatusValue.IN_PROGRESS
        ),
        _actor(),
    )
    [event] = sent
    assert (event.data.from_status, event.data.to_status) == ("todo", "in_progress")


@pytest.mark.asyncio
@pytest.mark.parametrize("step", [1, 2, 3, 4])
async def test_assign_rollback_emits_nothing(events, assign_repos, enqueue_calls, step):
    sent, calls = events
    task = _task(TaskStatus.TODO)
    assign_repos(task)
    db = _db(calls)

    with pytest.raises(task_service.SimulatedAssignmentFailureError):
        await TaskService.assign_task(
            db,
            task.id,
            TaskAssignRequest(assignee_id=uuid.uuid4()),
            _actor(),
            simulate_failure=True,
            simulate_failure_step=step,
        )
    db.rollback.assert_awaited_once()
    assert calls == []
    assert sent == []
    assert enqueue_calls == []


@pytest.mark.asyncio
async def test_publish_failure_does_not_fail_the_request(
    status_repos, monkeypatch, caplog
):
    broken = SimpleNamespace(
        xadd=AsyncMock(side_effect=ConnectionError("down")), publish=AsyncMock()
    )
    monkeypatch.setattr(publisher, "_redis", broken)
    task = _task(TaskStatus.TODO)
    status_repos(task)
    caplog.set_level(logging.WARNING, logger="taskflow.events")

    result = await TaskService.update_task_status(
        _db([]), task.id, TaskStatusUpdate(status=TaskStatusValue.IN_PROGRESS), _actor()
    )

    assert result is task
    assert "not published" in caplog.text


@pytest.mark.asyncio
async def test_unsent_event_stays_in_the_outbox(status_repos, monkeypatch):
    """Redis down: the event is committed in the outbox and not marked sent,
    so the relay sends it later instead of it being lost."""

    async def redis_down(_event):
        return False

    monkeypatch.setattr(task_service, "publish_task_event", redis_down)
    task = _task(TaskStatus.TODO)
    status_repos(task)
    calls: list[str] = []
    db = _db(calls)

    await TaskService.update_task_status(
        db, task.id, TaskStatusUpdate(status=TaskStatusValue.IN_PROGRESS), _actor()
    )

    assert calls == ["stage:task_event", "commit"]
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_unqueued_notification_stays_in_the_outbox(
    events, assign_repos, monkeypatch
):
    """Broker down: only the sent event is marked; the notification row waits."""
    _sent, calls = events

    async def broker_down(_history_id):
        calls.append("enqueue")
        return False

    monkeypatch.setattr(task_service, "enqueue_assignment_notification", broker_down)
    marked: list[list[uuid.UUID]] = []

    async def fake_mark_sent(_db, ids):
        marked.append(list(ids))

    monkeypatch.setattr(task_service, "mark_sent", fake_mark_sent)
    task = _task(TaskStatus.TODO)
    assign_repos(task)

    *_, queued_flag = await TaskService.assign_task(
        _db(calls), task.id, TaskAssignRequest(assignee_id=uuid.uuid4()), _actor()
    )

    assert queued_flag is False
    [event] = _sent
    assert marked == [[event.event_id]]


@pytest.mark.asyncio
async def test_publisher_sends_json_to_channel(monkeypatch):
    redis = SimpleNamespace(xadd=AsyncMock(), publish=AsyncMock())
    monkeypatch.setattr(publisher, "_redis", redis)
    event = TaskEvent(
        type=TaskEventType.ASSIGNED,
        actor_id=uuid.uuid4(),
        task_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
    )

    assert await publish_task_event(event) is True
    channel, payload = redis.publish.await_args.args
    assert channel == TASK_EVENTS_CHANNEL
    body = json.loads(payload)
    assert body["type"] == "task.assigned"
    assert body["version"] == 1
    assert body["event_id"] == str(event.event_id)
    assert set(body["data"]) == {
        "from_status",
        "to_status",
        "assignee_id",
        "comment",
    }
    stream, fields = redis.xadd.await_args.args
    assert stream == TASK_EVENTS_STREAM
    assert fields == {"event": payload}
    assert redis.xadd.await_args.kwargs == {"maxlen": 10_000, "approximate": True}


@pytest.mark.asyncio
async def test_publisher_without_redis_logs_and_returns_false(monkeypatch, caplog):
    monkeypatch.setattr(publisher, "_redis", None)
    caplog.set_level(logging.WARNING, logger="taskflow.events")
    event = TaskEvent(
        type=TaskEventType.STATUS_CHANGED,
        actor_id=uuid.uuid4(),
        task_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
    )
    assert await publish_task_event(event) is False
    assert "not published" in caplog.text


def test_event_defaults():
    ids = {
        "actor_id": uuid.uuid4(),
        "task_id": uuid.uuid4(),
        "project_id": uuid.uuid4(),
    }
    a = TaskEvent(type=TaskEventType.ASSIGNED, **ids)
    b = TaskEvent(type=TaskEventType.ASSIGNED, **ids)
    assert a.event_id != b.event_id
    assert a.version == 1
    assert a.task_revision is None
    assert a.occurred_at.tzinfo is UTC
    assert TaskEvent.model_validate_json(a.model_dump_json()) == a


def test_event_contract_names_and_comment_payload():
    event = TaskEvent(
        type=TaskEventType.STATUS_CHANGED,
        actor_id=uuid.uuid4(),
        task_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
        data=TaskEventData(
            from_status="todo",
            to_status="in_progress",
            comment="Starting now",
        ),
    )

    assert {event_type.value for event_type in TaskEventType} == {
        "task.assigned",
        "task.status_changed",
    }
    assert event.model_dump(mode="json")["data"]["comment"] == "Starting now"


@pytest.mark.parametrize(
    "overrides",
    [
        {"version": 2},
        {"task_revision": 0},
        {"occurred_at": "2026-12-09T00:00:00"},
        {"type": "task.commented"},
        {"unexpected": True},
    ],
)
def test_event_contract_rejects_invalid_envelopes(overrides):
    payload = {
        "type": "task.status_changed",
        "actor_id": str(uuid.uuid4()),
        "task_id": str(uuid.uuid4()),
        "project_id": str(uuid.uuid4()),
    }
    payload.update(overrides)

    with pytest.raises(ValidationError):
        TaskEvent.model_validate(payload)
