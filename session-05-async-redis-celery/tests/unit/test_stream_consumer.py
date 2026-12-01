"""Redis Streams consumer group: ack, replay, reclaim and dedupe (real Redis)."""

from __future__ import annotations

import uuid

import pytest
import pytest_asyncio
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import settings
from app.events import publisher
from app.events.publisher import publish_task_event
from app.events.schemas import TaskEvent, TaskEventType
from app.events.stream_consumer import SimulatedCrashError, StreamConsumer


@pytest_asyncio.fixture
async def redis(monkeypatch):
    client = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    try:
        await client.ping()
    except (RedisError, OSError):
        await client.aclose()
        pytest.skip("Redis is not running")
    stream = f"test:stream:{uuid.uuid4().hex}"
    monkeypatch.setattr(publisher, "_redis", client)
    monkeypatch.setattr(publisher, "TASK_EVENTS_STREAM", stream)
    yield client, stream
    await client.delete(stream)
    async for key in client.scan_iter("taskflow:events:processed:test-*"):
        await client.delete(key)
    await client.aclose()


def _event() -> TaskEvent:
    return TaskEvent(
        type=TaskEventType.ASSIGNED,
        actor_id=uuid.uuid4(),
        task_id=uuid.uuid4(),
        project_id=uuid.uuid4(),
    )


def _consumer(redis, stream, name="c1", **kwargs) -> StreamConsumer:
    return StreamConsumer(
        redis, consumer=name, stream=stream, group="test-group", **kwargs
    )


async def _pending(redis, stream) -> int:
    return (await redis.xpending(stream, "test-group"))["pending"]


@pytest.mark.asyncio
async def test_group_creation_is_idempotent(redis):
    client, stream = redis
    consumer = _consumer(client, stream)
    await consumer.ensure_group()
    await consumer.ensure_group()
    groups = await client.xinfo_groups(stream)
    assert [g["name"] for g in groups] == ["test-group"]


@pytest.mark.asyncio
async def test_publisher_uses_xadd_with_maxlen(redis):
    client, stream = redis
    await publish_task_event(_event())
    info = await client.xinfo_stream(stream)
    assert info["length"] == 1


@pytest.mark.asyncio
async def test_missed_events_are_processed_after_restart(redis, caplog):
    client, stream = redis
    await _consumer(client, stream).ensure_group()

    # consumer is "stopped": events pile up in the stream
    events = [_event() for _ in range(3)]
    for event in events:
        await publish_task_event(event)

    caplog.set_level("INFO", logger="taskflow.stream_consumer")
    assert await _consumer(client, stream).read_new() == 3
    for event in events:
        assert f"event_id={event.event_id}" in caplog.text
    assert await _pending(client, stream) == 0


@pytest.mark.asyncio
async def test_crash_before_ack_is_reclaimed_and_deduped(redis, caplog):
    client, stream = redis
    crashing = _consumer(client, stream, "c1", crash_before_ack=True)
    await crashing.ensure_group()
    event = _event()
    await publish_task_event(event)

    with pytest.raises(SimulatedCrashError):
        await crashing.read_new()
    assert await _pending(client, stream) == 1

    caplog.set_level("INFO", logger="taskflow.stream_consumer")
    rescuer = _consumer(client, stream, "c2", claim_min_idle_ms=0)
    assert await rescuer.reclaim() == 1
    assert "reclaimed with XAUTOCLAIM" in caplog.text
    assert f"duplicate event_id={event.event_id}" in caplog.text
    assert await _pending(client, stream) == 0


@pytest.mark.asyncio
async def test_same_event_twice_is_processed_once(redis, caplog):
    client, stream = redis
    consumer = _consumer(client, stream)
    await consumer.ensure_group()
    event = _event()
    await publish_task_event(event)
    await publish_task_event(event)

    caplog.set_level("INFO", logger="taskflow.stream_consumer")
    assert await consumer.read_new() == 2
    assert caplog.text.count(f"processed task.assigned event_id={event.event_id}") == 1
    assert "duplicate" in caplog.text
    assert await _pending(client, stream) == 0


@pytest.mark.asyncio
async def test_invalid_payload_is_acked(redis):
    client, stream = redis
    consumer = _consumer(client, stream)
    await consumer.ensure_group()
    await client.xadd(stream, {"event": "not json"})
    assert await consumer.read_new() == 1
    assert await _pending(client, stream) == 0
