from __future__ import annotations

import io
import json
import logging
import uuid
from collections.abc import AsyncIterator, Iterator

import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI, HTTPException, Request
from httpx import ASGITransport, AsyncClient
from prometheus_client import REGISTRY
from taskflow_shared.logging import RequestIDMiddleware

from app.observability.http import ObservabilityMiddleware
from app.observability.structured_logging import JsonFormatter, bind_log_context


def _sample(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


async def _fake_user(request: Request) -> str:
    if request.headers.get("Authorization") != "Bearer valid-token-value":
        raise HTTPException(status_code=401, detail="Not authenticated")
    bind_log_context(user_id="user-42")
    return "user-42"


def _build_app() -> RequestIDMiddleware:
    app = FastAPI()

    @app.get("/obs-test/projects/{project_id}/items/{item_id}")
    async def get_item(project_id: str, item_id: str, _: str = Depends(_fake_user)):
        return {"project_id": project_id, "item_id": item_id}

    @app.post("/obs-test/login")
    async def login(request: Request):
        await request.json()
        raise HTTPException(status_code=401, detail="Invalid credentials")

    @app.get("/obs-test/boom")
    async def boom():
        raise RuntimeError("database password=leaked-in-error went away")

    return RequestIDMiddleware(ObservabilityMiddleware(app))


@pytest.fixture
def http_logs() -> Iterator[io.StringIO]:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter(service="api"))
    logger = logging.getLogger("taskflow.http")
    previous_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        yield stream
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)


def _lines(stream: io.StringIO) -> list[dict]:
    return [json.loads(line) for line in stream.getvalue().splitlines()]


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=_build_app(), raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


ITEM_ROUTE = "/obs-test/projects/{project_id}/items/{item_id}"


@pytest.mark.asyncio
async def test_requests_are_counted_by_route_template_not_raw_path(client):
    ok = {"method": "GET", "route": ITEM_ROUTE, "status_class": "2xx"}
    before = _sample("http_requests_total", **ok)
    before_hist = _sample("http_request_duration_seconds_count", **ok)

    for _ in range(2):
        response = await client.get(
            f"/obs-test/projects/{uuid.uuid4()}/items/{uuid.uuid4()}",
            headers={"Authorization": "Bearer valid-token-value"},
        )
        assert response.status_code == 200

    assert _sample("http_requests_total", **ok) == before + 2
    assert _sample("http_request_duration_seconds_count", **ok) == before_hist + 2


@pytest.mark.asyncio
async def test_status_classes_unmatched_paths_and_unknown_methods(client):
    unauth = {"method": "GET", "route": ITEM_ROUTE, "status_class": "4xx"}
    unmatched = {"method": "GET", "route": "unmatched", "status_class": "4xx"}
    other = {"method": "OTHER", "route": "unmatched", "status_class": "4xx"}
    before = [
        _sample("http_requests_total", **labels)
        for labels in (unauth, unmatched, other)
    ]

    await client.get(f"/obs-test/projects/p/items/{uuid.uuid4()}")
    await client.get(f"/no-such-path/{uuid.uuid4()}")
    await client.request("PROPFIND", "/whatever")

    after = [
        _sample("http_requests_total", **labels)
        for labels in (unauth, unmatched, other)
    ]
    assert after == [value + 1 for value in before]


@pytest.mark.asyncio
async def test_unhandled_exception_is_a_5xx_with_error_category(client, http_logs):
    labels = {"method": "GET", "route": "/obs-test/boom", "status_class": "5xx"}
    before = _sample("http_requests_total", **labels)

    response = await client.get("/obs-test/boom")

    assert response.status_code == 500
    assert _sample("http_requests_total", **labels) == before + 1
    (line,) = _lines(http_logs)
    assert line["level"] == "ERROR"
    assert line["outcome"] == "server_error"
    assert line["error_category"] == "unhandled_exception"
    assert line["exc_type"] == "RuntimeError"


@pytest.mark.asyncio
async def test_request_log_has_request_user_project_and_timing_fields(
    client, http_logs
):
    project_id = str(uuid.uuid4())
    response = await client.get(
        f"/obs-test/projects/{project_id}/items/item-1",
        headers={
            "Authorization": "Bearer valid-token-value",
            "X-Request-ID": "trace-abc-123",
        },
    )

    assert response.headers["X-Request-ID"] == "trace-abc-123"
    (line,) = _lines(http_logs)
    assert line["logger"] == "taskflow.http"
    assert line["request_id"] == "trace-abc-123"
    assert line["user_id"] == "user-42"
    assert line["project_id"] == project_id
    assert line["operation"] == f"GET {ITEM_ROUTE}"
    assert line["outcome"] == "success"
    assert line["status_code"] == 200
    assert isinstance(line["duration_ms"], float)
    assert "error_category" not in line


@pytest.mark.asyncio
async def test_request_logs_never_contain_credentials_or_bodies(client, http_logs):
    await client.post(
        "/obs-test/login",
        json={"email": "a@example.com", "password": "body-password-value"},
        headers={"Authorization": "Bearer header-token-value"},
    )
    await client.get(
        "/obs-test/projects/p/items/i",
        headers={"Authorization": "Bearer another-token-value"},
    )

    output = http_logs.getvalue()
    for secret in ("body-password-value", "header-token-value", "another-token-value"):
        assert secret not in output
    first, second = _lines(http_logs)
    assert first["error_category"] == "unauthenticated"
    assert second["error_category"] == "unauthenticated"


@pytest.mark.asyncio
async def test_api_exposes_metrics_endpoint_without_ids_in_labels():
    from app.main import app, application

    task_id = str(uuid.uuid4())
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="http://test"
    ) as ac:
        await ac.get(f"/tasks/{task_id}")
        response = await ac.get("/metrics")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    body = response.text
    assert "http_requests_total" in body
    assert "http_request_duration_seconds_bucket" in body
    assert 'route="/tasks/{task_id}"' in body
    assert "ws_connections" in body
    assert task_id not in body
    assert "/metrics" not in app.openapi()["paths"]


@pytest_asyncio.fixture
async def real_app_client() -> AsyncIterator[AsyncClient]:
    from app.main import application

    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="http://test"
    ) as ac:
        yield ac


@pytest.mark.asyncio
async def test_metrics_is_open_when_no_token_is_configured(
    real_app_client, monkeypatch
):
    from app.core.config import settings

    monkeypatch.setattr(settings, "METRICS_TOKEN", "")

    response = await real_app_client.get("/metrics")

    assert response.status_code == 200
    assert "http_requests_total" in response.text


@pytest.mark.asyncio
async def test_metrics_requires_the_bearer_token_when_configured(
    real_app_client, monkeypatch
):
    from app.core.config import settings

    monkeypatch.setattr(settings, "METRICS_TOKEN", "scrape-secret-value")

    missing = await real_app_client.get("/metrics")
    wrong = await real_app_client.get(
        "/metrics", headers={"Authorization": "Bearer wrong-value"}
    )
    wrong_scheme = await real_app_client.get(
        "/metrics", headers={"Authorization": "Basic scrape-secret-value"}
    )
    ok = await real_app_client.get(
        "/metrics", headers={"Authorization": "Bearer scrape-secret-value"}
    )

    assert missing.status_code == 401
    assert missing.headers["WWW-Authenticate"] == "Bearer"
    assert wrong.status_code == 401
    assert wrong_scheme.status_code == 401
    assert "http_requests_total" not in missing.text
    assert ok.status_code == 200
    assert "http_requests_total" in ok.text
