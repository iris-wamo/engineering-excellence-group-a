"""Liveness and readiness probes, with Postgres/Redis really unreachable.

"Unreachable" here is a real connection attempt to a closed local port, not a
mock, so the tests exercise the same failure path as a dependency outage.
These tests need no running services.
"""

from __future__ import annotations

import asyncio
import socket
import tomllib
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import create_async_engine
from taskflow_shared.config import AppEnvironment

from app.api.v1.routes import health
from app.core.config import settings
from app.main import app

PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"


def _closed_port() -> int:
    """A local port with nothing listening on it (connections are refused)."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def _ok(_request) -> None:
    return None


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    """App without its lifespan: no real Redis or Postgres is opened."""
    previous_redis = getattr(app.state, "redis", None)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        yield http
    app.state.redis = previous_redis


@pytest.fixture
def postgres_unreachable(monkeypatch: pytest.MonkeyPatch):
    engine = create_async_engine(
        f"postgresql+asyncpg://user:pass@127.0.0.1:{_closed_port()}/taskflow"
    )
    monkeypatch.setattr(health, "engine", engine)
    return engine


@pytest_asyncio.fixture
async def redis_unreachable() -> AsyncIterator[Redis]:
    redis = Redis(host="127.0.0.1", port=_closed_port(), socket_connect_timeout=1)
    app.state.redis = redis
    yield redis
    await redis.aclose()


@pytest.mark.asyncio
async def test_live_is_ok_without_any_dependency(client, monkeypatch):
    monkeypatch.setenv("GIT_SHA", "abc1234")
    app.state.redis = None

    response = await client.get("/health/live")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "version": app.version,
        "commit": "abc1234",
    }


@pytest.mark.asyncio
async def test_version_reports_commit_and_environment(client, monkeypatch):
    monkeypatch.setenv("GIT_SHA", "abc1234")
    monkeypatch.setattr(settings, "ENVIRONMENT", AppEnvironment.PRODUCTION)
    app.state.redis = None

    response = await client.get("/version")

    assert response.status_code == 200
    assert response.json() == {
        "version": app.version,
        "git_sha": "abc1234",
        "environment": "production",
    }


@pytest.mark.asyncio
async def test_version_says_unknown_when_run_from_source(client, monkeypatch):
    monkeypatch.delenv("GIT_SHA", raising=False)

    response = await client.get("/version")

    assert response.status_code == 200
    assert response.json()["git_sha"] == "unknown"


@pytest.mark.asyncio
async def test_root_redirects_to_api_docs(client):
    response = await client.get("/")

    assert response.status_code == 307
    assert response.headers["location"] == "/docs"


@pytest.mark.asyncio
async def test_ready_is_ok_when_all_dependencies_respond(client, monkeypatch):
    monkeypatch.setattr(health, "_check_postgres", _ok)
    monkeypatch.setattr(health, "_check_redis", _ok)

    response = await client.get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "checks": {"postgres": "ok", "redis": "ok"},
        "failing": [],
    }


@pytest.mark.asyncio
async def test_ready_returns_503_naming_postgres_when_unreachable(
    client, monkeypatch, postgres_unreachable
):
    monkeypatch.setattr(health, "_check_redis", _ok)

    response = await client.get("/health/ready")

    assert response.status_code == 503
    assert response.json() == {
        "status": "not_ready",
        "checks": {"postgres": "unavailable", "redis": "ok"},
        "failing": ["postgres"],
    }
    await postgres_unreachable.dispose()


@pytest.mark.asyncio
@pytest.mark.usefixtures("redis_unreachable")
async def test_ready_returns_503_naming_redis_when_unreachable(client, monkeypatch):
    monkeypatch.setattr(health, "_check_postgres", _ok)

    response = await client.get("/health/ready")

    assert response.status_code == 503
    assert response.json() == {
        "status": "not_ready",
        "checks": {"postgres": "ok", "redis": "unavailable"},
        "failing": ["redis"],
    }


@pytest.mark.asyncio
@pytest.mark.usefixtures("redis_unreachable")
async def test_ready_names_both_when_both_unreachable(client, postgres_unreachable):
    response = await client.get("/health/ready")

    assert response.status_code == 503
    assert response.json()["failing"] == ["postgres", "redis"]
    await postgres_unreachable.dispose()


@pytest.mark.asyncio
async def test_ready_returns_503_when_redis_client_never_started(client, monkeypatch):
    monkeypatch.setattr(health, "_check_postgres", _ok)
    app.state.redis = None

    response = await client.get("/health/ready")

    assert response.status_code == 503
    assert response.json()["failing"] == ["redis"]


@pytest.mark.asyncio
async def test_ready_returns_503_quickly_when_a_dependency_hangs(client, monkeypatch):
    async def hang(_request) -> None:
        await asyncio.sleep(30)

    monkeypatch.setattr(health, "READINESS_CHECK_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(health, "_check_postgres", hang)
    monkeypatch.setattr(health, "_check_redis", _ok)

    async with asyncio.timeout(5):
        response = await client.get("/health/ready")

    assert response.status_code == 503
    assert response.json()["failing"] == ["postgres"]


@pytest.mark.asyncio
async def test_ready_body_leaks_no_connection_details(client, postgres_unreachable):
    app.state.redis = None

    response = await client.get("/health/ready")

    body = response.text
    for secret in ("127.0.0.1", "user:pass", "postgresql", "refused"):
        assert secret not in body
    await postgres_unreachable.dispose()


def test_app_version_matches_pyproject():
    """The image's version tag is read from pyproject; the API must agree."""
    with PYPROJECT.open("rb") as file:
        assert app.version == tomllib.load(file)["project"]["version"]
