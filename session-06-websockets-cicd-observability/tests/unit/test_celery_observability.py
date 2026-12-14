from __future__ import annotations

import io
import json
import logging
import os
import socket
import subprocess
import sys
import textwrap
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest
from celery import Celery
from prometheus_client import REGISTRY

from app.observability.celery_metrics import (
    REQUEST_ID_HEADER,
    CeleryTracePayloadFilter,
    _propagate_request_id,
    start_worker_metrics_server,
)
from app.observability.structured_logging import JsonFormatter, log_context

PROJECT_ROOT = Path(__file__).resolve().parents[2]

test_app = Celery("observability-tests")
_attempts: dict[str, int] = {}


@test_app.task(name="obs_test.ok")
def ok_task() -> str:
    logging.getLogger("obs_test").info("inside the task")
    return "done"


@test_app.task(name="obs_test.broken")
def broken_task() -> None:
    raise ValueError("permanent problem")


@test_app.task(
    name="obs_test.flaky",
    autoretry_for=(ConnectionError,),
    max_retries=1,
    default_retry_delay=0,
)
def flaky_task(key: str) -> str:
    _attempts[key] = _attempts.get(key, 0) + 1
    if _attempts[key] == 1:
        raise ConnectionError("broker hiccup")
    return "recovered"


def _sample(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


@pytest.fixture
def task_logs() -> Iterator[io.StringIO]:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter(service="worker"))
    root = logging.getLogger()
    previous_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    try:
        yield stream
    finally:
        root.removeHandler(handler)
        root.setLevel(previous_level)


def _event_lines(stream: io.StringIO) -> list[dict]:
    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    return [line for line in lines if line.get("event") == "celery_task"]


def test_success_is_counted_timed_and_logged(task_logs):
    before = _sample("celery_task_succeeded_total", task_name="obs_test.ok")
    before_hist = _sample(
        "celery_task_duration_seconds_count", task_name="obs_test.ok", outcome="success"
    )

    result = ok_task.apply(headers={REQUEST_ID_HEADER: "req-from-api"})

    assert result.get() == "done"
    assert _sample("celery_task_succeeded_total", task_name="obs_test.ok") == before + 1
    assert (
        _sample(
            "celery_task_duration_seconds_count",
            task_name="obs_test.ok",
            outcome="success",
        )
        == before_hist + 1
    )
    lines = [json.loads(line) for line in task_logs.getvalue().splitlines()]
    inside = next(line for line in lines if line["message"] == "inside the task")
    assert inside["request_id"] == "req-from-api"
    assert inside["celery_task_name"] == "obs_test.ok"
    (event,) = _event_lines(task_logs)
    assert event["operation"] == "obs_test.ok"
    assert event["outcome"] == "success"
    assert event["request_id"] == "req-from-api"
    assert event["attempt"] == 1
    assert isinstance(event["duration_ms"], float)


def test_failure_is_counted_and_categorised(task_logs):
    before = _sample("celery_task_failed_total", task_name="obs_test.broken")

    result = broken_task.apply()

    assert result.failed()
    assert (
        _sample("celery_task_failed_total", task_name="obs_test.broken") == before + 1
    )
    (event,) = _event_lines(task_logs)
    assert event["level"] == "ERROR"
    assert event["outcome"] == "failure"
    assert event["error_category"] == "ValueError"


def test_retry_then_success_counts_one_retry_and_one_success(task_logs):
    name = "obs_test.flaky"
    retried = _sample("celery_task_retried_total", task_name=name)
    succeeded = _sample("celery_task_succeeded_total", task_name=name)

    flaky_task.apply(args=("retry-case",))

    assert _sample("celery_task_retried_total", task_name=name) == retried + 1
    assert _sample("celery_task_succeeded_total", task_name=name) == succeeded + 1
    outcomes = {line["outcome"]: line for line in _event_lines(task_logs)}
    assert outcomes["retry"]["error_category"] == "ConnectionError"
    assert outcomes["retry"]["attempt"] == 1
    assert outcomes["success"]["attempt"] == 2


def test_publishing_copies_the_current_request_id_into_headers():
    headers: dict = {}
    with log_context(request_id="req-xyz"):
        _propagate_request_id(headers=headers)
    assert headers[REQUEST_ID_HEADER] == "req-xyz"

    outside: dict = {}
    _propagate_request_id(headers=outside)
    assert REQUEST_ID_HEADER not in outside


def test_celery_trace_logs_drop_task_arguments_and_results():
    record = logging.LogRecord(
        "celery.app.trace",
        logging.INFO,
        __file__,
        1,
        "Task %(name)s[%(id)s] succeeded in %(runtime)ss: %(return_value)s",
        None,
        None,
    )
    data = {
        "name": "taskflow.x",
        "id": "1",
        "runtime": 0.1,
        "return_value": "{'password': 'secret-result'}",
        "args": "('secret-arg',)",
        "kwargs": "{}",
    }
    record.args = data
    record.data = data

    assert CeleryTracePayloadFilter().filter(record)
    message = record.getMessage()
    assert "secret-result" not in message
    assert "secret-arg" not in str(record.data)
    assert record.data["name"] == "taskflow.x"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_worker_metrics_endpoint_is_scrapable():
    ok_task.apply()
    port = _free_port()

    start_worker_metrics_server(port)

    with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5) as r:
        body = r.read().decode()
    assert 'celery_task_succeeded_total{task_name="obs_test.ok"}' in body
    assert "celery_task_duration_seconds_bucket" in body


def test_worker_metrics_aggregate_prefork_child_processes(tmp_path):
    port = _free_port()
    script = textwrap.dedent(
        f"""
        import multiprocessing
        import urllib.request

        from prometheus_client import multiprocess

        from app.observability.celery_metrics import (
            CELERY_TASK_SUCCEEDED,
            start_worker_metrics_server,
        )


        def child():
            CELERY_TASK_SUCCEEDED.labels("obs_test.child").inc()


        if __name__ == "__main__":
            ctx = multiprocessing.get_context("fork")
            for _ in range(2):
                proc = ctx.Process(target=child)
                proc.start()
                proc.join()
                multiprocess.mark_process_dead(proc.pid)
            start_worker_metrics_server({port})
            url = "http://127.0.0.1:{port}/metrics"
            print(urllib.request.urlopen(url, timeout=5).read().decode())
        """
    )

    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=PROJECT_ROOT,
        env={**os.environ, "PROMETHEUS_MULTIPROC_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    expected = 'celery_task_succeeded_total{task_name="obs_test.child"} 2.0'
    assert expected in completed.stdout
