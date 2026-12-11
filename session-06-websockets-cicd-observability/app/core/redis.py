"""One async Redis client and connection pool per running API process."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from redis.asyncio import Redis

from app.core.config import settings
from app.events.publisher import bind_redis
from app.events.websocket_fanout import (
    RedisTaskEventFanout,
    WebSocketConnectionManager,
)


@asynccontextmanager
async def redis_lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Verify Redis at startup and release its pool, even if startup fails."""
    client = Redis.from_url(
        settings.REDIS_URL,
        decode_responses=True,
        socket_connect_timeout=5,
        # Blocking commands use their own server-side wait, which can exceed 5s.
        socket_timeout=None,
        health_check_interval=30,
    )
    manager: WebSocketConnectionManager | None = None
    fanout_task: asyncio.Task[None] | None = None
    try:
        # Bound readiness separately from the shared client's command behavior.
        async with asyncio.timeout(5):
            await client.ping()
        app.state.redis = client
        bind_redis(client)
        manager = WebSocketConnectionManager()
        app.state.websocket_manager = manager
        fanout_task = asyncio.create_task(
            RedisTaskEventFanout(client, manager).run(),
            name="redis-task-event-fanout",
        )
        yield
    finally:
        if fanout_task is not None:
            fanout_task.cancel()
            await asyncio.gather(fanout_task, return_exceptions=True)
        if manager is not None:
            await manager.close_all()
        app.state.websocket_manager = None
        app.state.redis = None
        bind_redis(None)
        await client.aclose()


def get_optional_redis(request: Request) -> Redis | None:
    """Shared client, or None so callers can fall back when Redis is unavailable."""
    return getattr(request.app.state, "redis", None)


def get_redis(request: Request) -> Redis:
    """Return the shared client; callers should bound request-path operations."""
    client = getattr(request.app.state, "redis", None)
    if client is None:
        raise RuntimeError("Redis client is unavailable; run the app lifespan first")
    return client
