from __future__ import annotations

import asyncio
import uuid

import pytest
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import settings
from app.events.publisher import TASK_EVENTS_CHANNEL
from app.events.schemas import TaskEvent, TaskEventType
from app.events.websocket_fanout import (
    RedisTaskEventFanout,
    WebSocketConnectionManager,
)


class _Socket:
    def __init__(self):
        self.messages: asyncio.Queue[dict] = asyncio.Queue()

    async def send_json(self, payload):
        await self.messages.put(payload)

    async def close(self, *, code: int, reason: str):
        self.closed = (code, reason)


@pytest.mark.asyncio
async def test_redis_fans_event_out_to_two_api_instance_managers():
    publisher = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    instance_redis = [
        Redis.from_url(settings.REDIS_URL, decode_responses=True),
        Redis.from_url(settings.REDIS_URL, decode_responses=True),
    ]
    try:
        await publisher.ping()
    except (RedisError, OSError):
        await publisher.aclose()
        for redis in instance_redis:
            await redis.aclose()
        pytest.skip("Redis is not running")

    managers = [WebSocketConnectionManager(), WebSocketConnectionManager()]
    sockets = [_Socket(), _Socket()]
    project_id = uuid.uuid4()
    event = TaskEvent(
        type=TaskEventType.STATUS_CHANGED,
        actor_id=uuid.uuid4(),
        task_id=uuid.uuid4(),
        project_id=project_id,
    )
    tasks: list[asyncio.Task] = []
    try:
        for manager, socket in zip(managers, sockets, strict=True):
            connection = await manager.connect(
                socket, project_id=project_id, user_id=uuid.uuid4()
            )
            manager.activate(connection)
        existing_subscribers = await publisher.pubsub_numsub(TASK_EVENTS_CHANNEL)
        existing_subscriber_count = (
            existing_subscribers[0][1] if existing_subscribers else 0
        )
        tasks = [
            asyncio.create_task(RedisTaskEventFanout(redis, manager).run())
            for redis, manager in zip(instance_redis, managers, strict=True)
        ]

        async with asyncio.timeout(5):
            while True:
                subscribers = await publisher.pubsub_numsub(TASK_EVENTS_CHANNEL)
                if subscribers and subscribers[0][1] >= existing_subscriber_count + len(
                    tasks
                ):
                    break
                await asyncio.sleep(0.05)

        await publisher.publish(TASK_EVENTS_CHANNEL, event.model_dump_json())
        delivered = await asyncio.gather(
            *(asyncio.wait_for(socket.messages.get(), timeout=2) for socket in sockets)
        )

        assert delivered == [event.model_dump(mode="json")] * 2
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(*(manager.close_all() for manager in managers))
        await publisher.aclose()
        for redis in instance_redis:
            await redis.aclose()
