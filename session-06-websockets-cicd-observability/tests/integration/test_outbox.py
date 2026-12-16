"""Transactional outbox (#84): nothing committed is lost when Redis or the
broker is down, and the relay sends each unsent row once."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.services.task_service as task_service
from app.api.dependencies.deps import get_db
from app.core.config import settings
from app.events.outbox import (
    TOPIC_ASSIGNMENT_NOTIFICATION,
    TOPIC_TASK_EVENT,
    relay_unsent,
)
from app.events.schemas import TaskEvent, TaskEventType
from app.main import app
from app.models.outbox_event import OutboxEvent
from app.repositories.outbox_repository import OutboxRepository
from app.worker import tasks as worker_tasks
from app.worker.celery_app import celery_app
from tests.auth_helpers import add_project_member, admin_headers, bearer
from tests.test_task_assignment import _create_project, _create_task, _create_user

# Large enough to reach this test's rows behind any left by other tests.
BATCH = 10_000


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    """API client on the test database (no app lifespan, so no Redis client:
    the request cannot publish events, like when Redis is down)."""
    engine = create_async_engine(settings.test_database_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def override_get_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as ac:
        ac.headers.update(await admin_headers(factory))
        yield ac
    app.dependency_overrides.clear()
    await engine.dispose()


@pytest_asyncio.fixture
async def session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(settings.test_database_url)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _task_rows(
    factory: async_sessionmaker[AsyncSession], task_id: str, history_id: str | None
) -> dict[str, OutboxEvent]:
    conditions = [OutboxEvent.payload["task_id"].astext == task_id]
    if history_id is not None:
        conditions.append(
            OutboxEvent.payload["assignment_history_id"].astext == history_id
        )
    async with factory() as db:
        rows = (await db.execute(select(OutboxEvent).where(or_(*conditions)))).scalars()
        return {row.topic: row for row in rows}


async def _insert(
    factory: async_sessionmaker[AsyncSession],
    *,
    age: timedelta = timedelta(minutes=1),
    published_age: timedelta | None = None,
) -> uuid.UUID:
    now = datetime.now(UTC)
    row = OutboxEvent(
        topic=TOPIC_TASK_EVENT,
        payload={"marker": str(uuid.uuid4())},
        created_at=now - age,
        published_at=now - published_age if published_age else None,
    )
    async with factory() as db:
        db.add(row)
        await db.commit()
    return row.id


async def _get(factory: async_sessionmaker[AsyncSession], row_id: uuid.UUID):
    async with factory() as db:
        return await db.get(OutboxEvent, row_id)


def _recording_sender(sent: list[uuid.UUID], *, result: bool = True):
    async def send(row: OutboxEvent) -> bool:
        sent.append(row.id)
        return result

    return send


async def _relay(factory, senders, *, now=None, grace=timedelta(seconds=5)):
    return await relay_unsent(
        factory,
        senders,
        now=now or datetime.now(UTC),
        grace=grace,
        batch_size=BATCH,
        retention=timedelta(hours=24),
    )


async def _assigned_task(client: AsyncClient) -> tuple[str, dict]:
    lead_id = await _create_user(client, "Lead")
    dev_id = await _create_user(client, "Dev")
    project_id = await _create_project(client, lead_id)
    task_id = await _create_task(client, project_id)
    await add_project_member(client, project_id, dev_id)
    response = await client.post(
        f"/tasks/{task_id}/assign",
        json={"assignee_id": dev_id},
        headers=bearer(lead_id),
    )
    assert response.status_code == 200
    return task_id, response.json()


@pytest.mark.asyncio
async def test_assignment_commits_its_messages_and_marks_them_sent(
    client: AsyncClient, session_factory, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(
        task_service, "publish_task_event", AsyncMock(return_value=True)
    )

    task_id, body = await _assigned_task(client)

    rows = await _task_rows(session_factory, task_id, body["assignment_history"]["id"])
    assert set(rows) == {TOPIC_TASK_EVENT, TOPIC_ASSIGNMENT_NOTIFICATION}
    assert all(row.published_at is not None for row in rows.values())
    event = TaskEvent.model_validate(rows[TOPIC_TASK_EVENT].payload)
    assert event.type == TaskEventType.ASSIGNED
    # The row id is the event id, so a resend carries the same id.
    assert rows[TOPIC_TASK_EVENT].id == event.event_id


@pytest.mark.asyncio
async def test_unsent_messages_wait_in_the_outbox_until_the_relay_sends_them(
    client: AsyncClient, session_factory, monkeypatch: pytest.MonkeyPatch
):
    """Redis and the broker down at commit time: the assignment still
    succeeds, and both messages are sent by the relay afterwards."""
    monkeypatch.setattr(
        task_service, "publish_task_event", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(
        task_service, "enqueue_assignment_notification", AsyncMock(return_value=False)
    )

    task_id, body = await _assigned_task(client)
    history_id = body["assignment_history"]["id"]
    assert body["notification_queued"] is False

    rows = await _task_rows(session_factory, task_id, history_id)
    assert set(rows) == {TOPIC_TASK_EVENT, TOPIC_ASSIGNMENT_NOTIFICATION}
    assert all(row.published_at is None for row in rows.values())

    events: list[TaskEvent] = []
    histories: list[str] = []

    async def send_event(row: OutboxEvent) -> bool:
        events.append(TaskEvent.model_validate(row.payload))
        return True

    async def send_notification(row: OutboxEvent) -> bool:
        histories.append(row.payload["assignment_history_id"])
        return True

    await _relay(
        session_factory,
        {
            TOPIC_TASK_EVENT: send_event,
            TOPIC_ASSIGNMENT_NOTIFICATION: send_notification,
        },
        now=datetime.now(UTC) + timedelta(minutes=1),
    )

    assert history_id in histories
    assert any(str(e.task_id) == task_id for e in events)
    rows = await _task_rows(session_factory, task_id, history_id)
    assert all(row.published_at is not None for row in rows.values())


@pytest.mark.asyncio
async def test_rolled_back_assignment_leaves_no_outbox_rows(
    client: AsyncClient, session_factory
):
    lead_id = await _create_user(client, "Lead")
    dev_id = await _create_user(client, "Dev")
    project_id = await _create_project(client, lead_id)
    task_id = await _create_task(client, project_id)
    await add_project_member(client, project_id, dev_id)

    response = await client.post(
        f"/tasks/{task_id}/assign?simulate_failure=true&simulate_failure_step=4",
        json={"assignee_id": dev_id},
        headers=bearer(lead_id),
    )

    assert response.status_code == 500
    assert await _task_rows(session_factory, task_id, None) == {}


@pytest.mark.asyncio
async def test_relay_leaves_recent_rows_to_the_request(session_factory):
    row_id = await _insert(session_factory, age=timedelta(seconds=0))
    sent: list[uuid.UUID] = []

    await _relay(session_factory, {TOPIC_TASK_EVENT: _recording_sender(sent)})

    assert row_id not in sent
    assert (await _get(session_factory, row_id)).published_at is None


@pytest.mark.asyncio
async def test_failed_send_is_recorded_and_retried_next_run(session_factory):
    row_id = await _insert(session_factory)

    await _relay(
        session_factory, {TOPIC_TASK_EVENT: _recording_sender([], result=False)}
    )
    row = await _get(session_factory, row_id)
    assert (row.published_at, row.attempts, row.last_error) == (None, 1, "send failed")

    sent: list[uuid.UUID] = []
    await _relay(session_factory, {TOPIC_TASK_EVENT: _recording_sender(sent)})
    assert row_id in sent
    assert (await _get(session_factory, row_id)).published_at is not None


@pytest.mark.asyncio
async def test_a_row_whose_send_raises_does_not_block_the_others(session_factory):
    """A malformed row is recorded as failed; the rest of the batch still goes."""
    poison = await _insert(session_factory, age=timedelta(minutes=2))
    good = await _insert(session_factory, age=timedelta(minutes=1))
    sent: list[uuid.UUID] = []

    async def send(row: OutboxEvent) -> bool:
        if row.id == poison:
            raise ValueError("bad payload")
        sent.append(row.id)
        return True

    await _relay(session_factory, {TOPIC_TASK_EVENT: send})

    assert good in sent
    assert (await _get(session_factory, good)).published_at is not None
    row = await _get(session_factory, poison)
    assert row.published_at is None
    assert row.last_error == "ValueError: bad payload"


@pytest.mark.asyncio
async def test_unknown_topic_is_recorded_not_sent(session_factory):
    row_id = await _insert(session_factory)

    await _relay(session_factory, {})

    row = await _get(session_factory, row_id)
    assert row.published_at is None
    assert row.last_error == "unknown topic 'task_event'"


@pytest.mark.asyncio
async def test_relay_purges_rows_sent_before_the_retention_window(session_factory):
    old = await _insert(
        session_factory, age=timedelta(days=3), published_age=timedelta(days=2)
    )
    recent = await _insert(
        session_factory, age=timedelta(hours=2), published_age=timedelta(hours=1)
    )

    summary = await _relay(session_factory, {})

    assert summary.purged >= 1
    assert await _get(session_factory, old) is None
    assert await _get(session_factory, recent) is not None


@pytest.mark.asyncio
async def test_overlapping_relays_never_send_the_same_row(session_factory):
    """A row locked by one relay run is skipped (not waited for) by another."""
    row_id = await _insert(session_factory)
    async with session_factory() as first:
        claimed = await OutboxRepository.claim_unpublished(
            first, created_before=datetime.now(UTC), limit=BATCH
        )
        assert row_id in {row.id for row in claimed}

        sent: list[uuid.UUID] = []
        await asyncio.wait_for(
            _relay(session_factory, {TOPIC_TASK_EVENT: _recording_sender(sent)}),
            timeout=10,
        )
        assert row_id not in sent
        await first.rollback()


@pytest.mark.asyncio
async def test_worker_senders_publish_the_event_and_queue_the_job(monkeypatch):
    published: list[tuple[TaskEvent, object]] = []
    queued: list[uuid.UUID] = []

    async def fake_publish(event, client):
        published.append((event, client))
        return True

    async def fake_enqueue(history_id):
        queued.append(history_id)
        return True

    monkeypatch.setattr(worker_tasks, "publish_task_event", fake_publish)
    monkeypatch.setattr(
        "app.worker.dispatch.enqueue_assignment_notification", fake_enqueue
    )
    client = object()
    senders = worker_tasks._outbox_senders(client)  # type: ignore[arg-type]
    event = TaskEvent(
        type=TaskEventType.STATUS_CHANGED,
        actor_id=uuid.uuid4(),
        task_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
    )
    history_id = uuid.uuid4()

    assert await senders[TOPIC_TASK_EVENT](
        SimpleNamespace(payload=event.model_dump(mode="json"))  # type: ignore[arg-type]
    )
    assert await senders[TOPIC_ASSIGNMENT_NOTIFICATION](
        SimpleNamespace(payload={"assignment_history_id": str(history_id)})  # type: ignore[arg-type]
    )
    assert published == [(event, client)]
    assert queued == [history_id]


def test_beat_runs_the_relay():
    entry = celery_app.conf.beat_schedule["relay-outbox"]
    assert entry["task"] == "taskflow.relay_outbox"
    assert entry["schedule"] == settings.OUTBOX_RELAY_INTERVAL_SECONDS
