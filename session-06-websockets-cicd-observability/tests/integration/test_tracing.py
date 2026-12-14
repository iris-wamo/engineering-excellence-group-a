from __future__ import annotations

import io
import json
import logging
import uuid
from collections.abc import AsyncIterator, Iterator

import pytest
import pytest_asyncio
import sqlalchemy.ext.asyncio as sa_async
from httpx import ASGITransport, AsyncClient
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from opentelemetry.trace import SpanKind
from sqlalchemy.orm import sessionmaker

from app.api.dependencies.deps import get_db
from app.auth.roles import UserRole
from app.core.config import settings
from app.main import app, application
from app.models.project import Project, ProjectPriority, ProjectStatus
from app.models.project_member import ProjectMember
from app.models.task import Task, TaskPriority, TaskStatus
from app.observability.structured_logging import JsonFormatter
from tests.auth_helpers import bearer, create_db_user

_exporter = InMemorySpanExporter()
trace.get_tracer_provider().add_span_processor(SimpleSpanProcessor(_exporter))


@pytest.fixture
def spans() -> Iterator[InMemorySpanExporter]:
    _exporter.clear()
    yield _exporter
    _exporter.clear()


@pytest.fixture
def http_logs() -> Iterator[io.StringIO]:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter(service="api"))
    logger = logging.getLogger("taskflow.http")
    previous_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        yield stream
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)


@pytest_asyncio.fixture
async def session_factory() -> AsyncIterator[sessionmaker]:
    engine = sa_async.create_async_engine(settings.test_database_url, echo=False)
    factory = sessionmaker(
        bind=engine, class_=sa_async.AsyncSession, expire_on_commit=False
    )

    async def override_get_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    yield factory
    app.dependency_overrides.pop(get_db, None)
    await engine.dispose()


async def _seed_task(factory: sessionmaker) -> tuple[uuid.UUID, uuid.UUID]:
    owner = await create_db_user(factory, prefix="trace_owner")
    member = await create_db_user(factory, role=UserRole.MEMBER, prefix="trace_member")
    suffix = uuid.uuid4().hex[:8]
    async with factory() as db:
        project = Project(
            title=f"Trace Project {suffix}",
            slug=f"trace-{suffix}",
            priority=ProjectPriority.MEDIUM,
            status=ProjectStatus.ACTIVE,
            owner_id=owner.id,
        )
        db.add(project)
        await db.flush()
        db.add(
            ProjectMember(
                project_id=project.id, user_id=member.id, member_role="member"
            )
        )
        task = Task(
            title=f"Trace Task {suffix}",
            project_id=project.id,
            priority=TaskPriority.MEDIUM,
            status=TaskStatus.TODO,
            assigned_to=member.id,
        )
        db.add(task)
        await db.commit()
        return member.id, task.id


def _hex(span: ReadableSpan) -> str:
    return format(span.context.trace_id, "032x")


def _is_descendant(
    span: ReadableSpan, ancestor: ReadableSpan, by_id: dict[int, ReadableSpan]
) -> bool:
    parent = span.parent
    while parent is not None:
        if parent.span_id == ancestor.context.span_id:
            return True
        node = by_id.get(parent.span_id)
        parent = node.parent if node else None
    return False


@pytest.mark.asyncio
async def test_status_update_is_traced_through_api_service_and_db(
    session_factory, spans, http_logs
):
    member_id, task_id = await _seed_task(session_factory)

    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="http://test"
    ) as client:
        response = await client.patch(
            f"/tasks/{task_id}/status",
            json={"status": "in_progress"},
            headers={**bearer(member_id), "X-Request-ID": "trace-test-1"},
        )

    assert response.status_code == 200
    finished = spans.get_finished_spans()
    server = next(
        s
        for s in finished
        if s.kind == SpanKind.SERVER and s.name == "PATCH /tasks/{task_id}/status"
    )
    trace_spans = [s for s in finished if s.context.trace_id == server.context.trace_id]
    by_id = {s.context.span_id: s for s in trace_spans}

    service = next(s for s in trace_spans if s.name == "TaskService.update_task_status")
    assert _is_descendant(service, server, by_id)
    assert service.attributes["taskflow.task_id"] == str(task_id)
    assert service.attributes["taskflow.status.to"] == "IN_PROGRESS"

    db_spans = [s for s in trace_spans if s.attributes.get("db.system") == "postgresql"]
    statements = " ".join(str(s.attributes.get("db.statement", "")) for s in db_spans)
    assert "UPDATE task" in statements
    assert "INSERT INTO task_status_history" in statements
    update = next(
        s
        for s in db_spans
        if str(s.attributes.get("db.statement", "")).startswith("UPDATE task")
    )
    assert _is_descendant(update, service, by_id)

    (line,) = [json.loads(raw) for raw in http_logs.getvalue().splitlines()]
    assert line["request_id"] == "trace-test-1"
    assert line["trace_id"] == _hex(server)
    assert line["operation"] == "PATCH /tasks/{task_id}/status"


@pytest.mark.asyncio
async def test_failed_status_change_marks_service_span_as_error(session_factory, spans):
    member_id, task_id = await _seed_task(session_factory)

    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="http://test"
    ) as client:
        response = await client.patch(
            f"/tasks/{task_id}/status",
            json={"status": "done"},
            headers=bearer(member_id),
        )

    assert response.status_code == 409
    service = next(
        s
        for s in spans.get_finished_spans()
        if s.name == "TaskService.update_task_status"
    )
    assert service.status.status_code.name == "ERROR"
    assert service.attributes["error.type"] == "InvalidTransitionError"
    assert not service.events


@pytest.mark.asyncio
async def test_metrics_and_health_requests_are_not_traced(spans):
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="http://test"
    ) as client:
        await client.get("/metrics")
        await client.get("/health/live")

    assert not [s for s in spans.get_finished_spans() if s.kind == SpanKind.SERVER]
