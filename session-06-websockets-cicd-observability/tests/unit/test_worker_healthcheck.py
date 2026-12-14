from __future__ import annotations

from pathlib import Path

import pytest

from app.worker import healthcheck
from app.worker.celery_app import celery_app


def _process(proc: Path, pid: int, *args: str) -> None:
    directory = proc / str(pid)
    directory.mkdir()
    (directory / "cmdline").write_bytes("\0".join(args).encode() + b"\0")


def test_beat_running_finds_the_celery_beat_process(tmp_path):
    _process(tmp_path, 1, "uv", "run", "celery", "-A", "app.worker.celery_app", "beat")
    _process(
        tmp_path,
        7,
        "/app/.venv/bin/python",
        "/app/.venv/bin/celery",
        "-A",
        "app.worker.celery_app",
        "beat",
        "--loglevel=INFO",
    )
    (tmp_path / "self").mkdir()

    assert healthcheck.beat_running(tmp_path)


def test_beat_running_ignores_the_uv_wrapper_and_other_processes(tmp_path):
    _process(tmp_path, 1, "uv", "run", "celery", "-A", "app.worker.celery_app", "beat")
    _process(
        tmp_path, 8, "/app/.venv/bin/python", "-m", "app.worker.healthcheck", "beat"
    )
    _process(
        tmp_path, 9, "/app/.venv/bin/celery", "-A", "app.worker.celery_app", "worker"
    )

    assert not healthcheck.beat_running(tmp_path)


def test_worker_responds_pings_its_own_node(monkeypatch):
    calls = {}

    def fake_ping(destination, timeout):
        calls["destination"] = destination
        calls["timeout"] = timeout
        return [{"celery@worker-1": {"ok": "pong"}}]

    monkeypatch.setattr(celery_app.control, "ping", fake_ping)

    assert healthcheck.worker_responds("worker-1", timeout=2)
    assert calls == {"destination": ["celery@worker-1"], "timeout": 2}


def test_worker_without_reply_is_unhealthy(monkeypatch):
    monkeypatch.setattr(celery_app.control, "ping", lambda **_: [])

    assert not healthcheck.worker_responds("worker-1")


@pytest.mark.parametrize(
    ("argv", "code"),
    [([], 2), (["flower"], 2), (["worker", "extra"], 2)],
)
def test_main_rejects_bad_arguments(argv, code):
    assert healthcheck.main(argv) == code


def test_main_reports_broker_errors_as_unhealthy(monkeypatch, capsys):
    def broken(*_, **__):
        raise ConnectionError("broker down")

    monkeypatch.setattr(healthcheck, "worker_responds", broken)

    assert healthcheck.main(["worker"]) == 1
    assert "ConnectionError" in capsys.readouterr().err


def test_main_returns_zero_when_healthy(monkeypatch):
    monkeypatch.setattr(healthcheck, "beat_running", lambda: True)

    assert healthcheck.main(["beat"]) == 0
