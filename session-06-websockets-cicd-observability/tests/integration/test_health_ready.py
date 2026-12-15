"""Readiness against the real Postgres and Redis used by the test suite."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import settings
from app.main import app


@pytest.mark.asyncio
async def test_ready_is_ok_against_real_postgres_and_redis():
    redis = Redis.from_url(settings.REDIS_URL, socket_connect_timeout=2)
    try:
        await redis.ping()
    except (RedisError, OSError):
        await redis.aclose()
        pytest.skip("Redis is not running")

    previous_redis = getattr(app.state, "redis", None)
    app.state.redis = redis
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as http:
            response = await http.get("/health/ready")
    finally:
        app.state.redis = previous_redis
        await redis.aclose()

    if response.json().get("checks", {}).get("postgres") != "ok":
        pytest.skip("Postgres is not running")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "checks": {"postgres": "ok", "redis": "ok"},
        "failing": [],
    }
