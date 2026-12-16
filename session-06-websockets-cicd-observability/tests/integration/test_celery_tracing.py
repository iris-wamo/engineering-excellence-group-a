"""One trace across the async boundary: the job a request queues runs in the
worker as part of the request's trace (#84)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from unittest.mock import Mock

import pytest
from celery.contrib.testing.worker import start_worker
from opentelemetry import trace
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from opentelemetry.trace import SpanKind
from redis import Redis
from redis.exceptions import RedisError

from app.core.config import settings
from app.observability import celery_tracing
from app.observability.tracing import configure_tracer_provider, instrument_worker
from app.worker.celery_app import celery_app
from app.worker.db import worker_engine
from app.worker.tasks import ping

_exporter = InMemorySpanExporter()
# Same provider the app uses (created once, whichever module asks first).
configure_tracer_provider("taskflow-test", "test", "none").add_span_processor(
    SimpleSpanProcessor(_exporter)
)


@pytest.fixture
def spans() -> Iterator[InMemorySpanExporter]:
    _exporter.clear()
    yield _exporter
    _exporter.clear()


@pytest.fixture
def broker() -> None:
    try:
        Redis.from_url(settings.CELERY_BROKER_URL, socket_connect_timeout=1).ping()
    except (RedisError, OSError):
        pytest.skip("Redis (Celery broker) is not running")


@pytest.mark.usefixtures("broker")
def test_worker_job_continues_the_request_trace(spans: InMemorySpanExporter):
    instrument_worker(worker_engine)
    # A queue of its own, so a running dev worker can't take the job.
    queue = f"test-trace-{uuid.uuid4().hex[:8]}"

    with start_worker(
        celery_app,
        pool="solo",
        queues=[queue],
        perform_ping_check=False,
        loglevel="WARNING",
    ):
        with trace.get_tracer("test").start_as_current_span("request") as request:
            result = ping.apply_async(queue=queue)
        assert result.get(timeout=15) == "pong"

    trace_id = request.get_span_context().trace_id
    by_name = {span.name: span for span in spans.get_finished_spans()}
    queued = by_name["apply_async/taskflow.ping"]
    ran = by_name["run/taskflow.ping"]
    assert (queued.kind, ran.kind) == (SpanKind.PRODUCER, SpanKind.CONSUMER)
    assert queued.context.trace_id == trace_id
    assert ran.context.trace_id == trace_id


def test_worker_tracing_is_off_when_no_exporter_is_set(monkeypatch):
    configure = Mock()
    instrument = Mock()
    monkeypatch.setattr(settings, "TRACING_EXPORTER", "none")
    monkeypatch.setattr(celery_tracing, "configure_tracer_provider", configure)
    monkeypatch.setattr(celery_tracing, "instrument_worker", instrument)

    celery_tracing._init_worker_tracing()

    configure.assert_not_called()
    instrument.assert_not_called()


def test_worker_tracing_uses_the_worker_service_name(monkeypatch):
    configured: list[tuple[str, str]] = []
    instrumented: list[object] = []
    monkeypatch.setattr(settings, "TRACING_EXPORTER", "console")
    monkeypatch.setattr(
        celery_tracing,
        "configure_tracer_provider",
        lambda name, _version, exporter: configured.append((name, exporter)),
    )
    monkeypatch.setattr(celery_tracing, "instrument_worker", instrumented.append)

    celery_tracing._init_worker_tracing()

    assert configured == [("taskflow-worker", "console")]
    assert instrumented == [worker_engine]
