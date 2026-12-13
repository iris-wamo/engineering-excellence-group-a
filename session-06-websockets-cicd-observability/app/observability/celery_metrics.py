from __future__ import annotations

import logging
import os
import time
from contextvars import Token
from typing import Any

from celery import Task, signals
from prometheus_client import (
    CollectorRegistry,
    Counter,
    Histogram,
    multiprocess,
    start_http_server,
)

from app.observability.structured_logging import (
    configure_logging,
    current_request_id,
    pop_log_context,
    push_log_context,
)

logger = logging.getLogger("taskflow.celery")

REQUEST_ID_HEADER = "taskflow_request_id"

CELERY_TASK_SUCCEEDED = Counter(
    "celery_task_succeeded", "Celery task runs that succeeded", ["task_name"]
)
CELERY_TASK_FAILED = Counter(
    "celery_task_failed",
    "Celery task runs that failed for good (no retry left or not retryable)",
    ["task_name"],
)
CELERY_TASK_RETRIED = Counter(
    "celery_task_retried", "Celery task runs that scheduled a retry", ["task_name"]
)
CELERY_TASK_DURATION = Histogram(
    "celery_task_duration_seconds",
    "Celery task processing time in seconds, by task and outcome",
    ["task_name", "outcome"],
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0),
)

_STATE_OUTCOME = {"SUCCESS": "success", "FAILURE": "failure", "RETRY": "retry"}


class _Run:
    __slots__ = ("error_category", "start", "token")

    def __init__(self, start: float, token: Token[dict[str, Any] | None]) -> None:
        self.start = start
        self.token = token
        self.error_category: str | None = None


_runs: dict[tuple[str, int], _Run] = {}

_PAYLOAD_LOGGERS = ("celery.app.trace", "celery.worker.strategy")
_TRACE_PAYLOAD_KEYS = ("args", "kwargs", "return_value")
OMITTED = "[omitted]"


def _run_key(task_id: str | None, request: Any) -> tuple[str, int]:
    return (task_id or "", int(getattr(request, "retries", 0) or 0))


class CeleryTracePayloadFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, dict):
            record.args = _without_payload(record.args)
        data = getattr(record, "data", None)
        if isinstance(data, dict):
            record.data = _without_payload(data)
        return True


def _without_payload(values: dict[str, Any]) -> dict[str, Any]:
    return {k: OMITTED if k in _TRACE_PAYLOAD_KEYS else v for k, v in values.items()}


def _task_name(task: Any) -> str:
    return str(getattr(task, "name", None) or "unknown")


@signals.before_task_publish.connect
def _propagate_request_id(headers: dict[str, Any] | None = None, **_: Any) -> None:
    request_id = current_request_id()
    if headers is not None and request_id:
        headers.setdefault(REQUEST_ID_HEADER, request_id)


@signals.task_prerun.connect
def _on_task_prerun(task_id: str, task: Task, **_: Any) -> None:
    request = task.request
    context = {
        "celery_task_id": task_id,
        "celery_task_name": _task_name(task),
        "attempt": (request.retries or 0) + 1,
        "request_id": getattr(request, REQUEST_ID_HEADER, None)
        or (request.headers or {}).get(REQUEST_ID_HEADER),
    }
    token = push_log_context(**{k: v for k, v in context.items() if v is not None})
    _runs[_run_key(task_id, request)] = _Run(time.perf_counter(), token)


@signals.task_success.connect
def _on_task_success(sender: Task | None = None, **_: Any) -> None:
    CELERY_TASK_SUCCEEDED.labels(_task_name(sender)).inc()


@signals.task_retry.connect
def _on_task_retry(
    sender: Task | None = None,
    request: Any = None,
    reason: Any = None,
    **_: Any,
) -> None:
    CELERY_TASK_RETRIED.labels(_task_name(sender)).inc()
    run = _runs.get(_run_key(getattr(request, "id", None), request))
    if run is not None:
        run.error_category = _category(getattr(reason, "exc", None) or reason)


@signals.task_failure.connect
def _on_task_failure(
    sender: Task | None = None,
    task_id: str | None = None,
    exception: BaseException | None = None,
    **_: Any,
) -> None:
    CELERY_TASK_FAILED.labels(_task_name(sender)).inc()
    run = _runs.get(_run_key(task_id, getattr(sender, "request", None)))
    if run is not None:
        run.error_category = _category(exception)


@signals.task_postrun.connect
def _on_task_postrun(
    task_id: str, task: Task, state: str | None = None, **_: Any
) -> None:
    run = _runs.pop(_run_key(task_id, task.request), None)
    if run is None:
        return
    duration = time.perf_counter() - run.start
    name = _task_name(task)
    result = _STATE_OUTCOME.get(state or "", (state or "unknown").lower())
    CELERY_TASK_DURATION.labels(name, result).observe(duration)
    level = logging.ERROR if result == "failure" else logging.INFO
    if result == "retry":
        level = logging.WARNING
    fields = {
        "event": "celery_task",
        "operation": name,
        "outcome": result,
        "duration_ms": round(duration * 1000, 2),
        "error_category": run.error_category,
    }
    try:
        logger.log(
            level,
            "task %s %s",
            name,
            result,
            extra={k: v for k, v in fields.items() if v is not None},
        )
    finally:
        pop_log_context(run.token)


def _category(error: Any) -> str | None:
    if error is None:
        return None
    return "retry" if isinstance(error, str) else type(error).__name__


@signals.setup_logging.connect
def _setup_worker_logging(loglevel: Any = None, **_: Any) -> None:
    configure_logging(service="worker", level=loglevel or "INFO")
    for name in _PAYLOAD_LOGGERS:
        payload_logger = logging.getLogger(name)
        if not any(
            isinstance(f, CeleryTracePayloadFilter) for f in payload_logger.filters
        ):
            payload_logger.addFilter(CeleryTracePayloadFilter())


def start_worker_metrics_server(port: int) -> CollectorRegistry | None:
    if port <= 0:
        return None
    multiproc_dir = os.environ.get("PROMETHEUS_MULTIPROC_DIR")
    if multiproc_dir:
        os.makedirs(multiproc_dir, exist_ok=True)
        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)  # type: ignore[no-untyped-call]
        start_http_server(port, registry=registry)
    else:
        from prometheus_client import REGISTRY as registry  # noqa: N811

        start_http_server(port)
    logger.info(
        "worker metrics listening on :%d/metrics",
        port,
        extra={"multiprocess": bool(multiproc_dir)},
    )
    return registry


@signals.worker_ready.connect
def _on_worker_ready(**_: Any) -> None:
    from app.core.config import settings

    try:
        start_worker_metrics_server(settings.CELERY_METRICS_PORT)
    except OSError as exc:
        logger.warning(
            "worker metrics server not started: %s",
            exc,
            extra={"error_category": type(exc).__name__},
        )


@signals.worker_process_shutdown.connect
def _on_worker_process_shutdown(pid: int | None = None, **_: Any) -> None:
    if os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        multiprocess.mark_process_dead(pid or os.getpid())  # type: ignore[no-untyped-call]
