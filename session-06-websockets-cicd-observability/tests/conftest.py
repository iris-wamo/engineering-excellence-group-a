"""Shared pytest setup.

Settings require JWT_SECRET_KEY; give the test run a fixed one before any
``app`` module is imported, unless the environment already provides one.
"""

import os
from collections.abc import Generator
from typing import Any

import pytest

os.environ.setdefault(
    "JWT_SECRET_KEY", "test-only-jwt-secret-key-not-for-production-use-0123456789"
)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport() -> Generator[None, Any, None]:
    """In CI, a missing backing service is a failure, not a skip.

    Locally, tests that need Redis skip with "... is not running" so the suite
    still runs without Docker. CI sets TESTS_REQUIRE_SERVICES=1: there, a broken
    service container must turn the gate red instead of silently skipping.
    """
    outcome = yield
    report = outcome.get_result()
    if not report.skipped or os.environ.get("TESTS_REQUIRE_SERVICES") != "1":
        return
    longrepr = report.longrepr
    reason = longrepr[2] if isinstance(longrepr, tuple) else str(longrepr)
    if "is not running" in reason:
        report.outcome = "failed"
        report.longrepr = f"Required service unavailable in CI: {reason}"


@pytest.fixture(autouse=True)
def enqueued_notifications(monkeypatch: pytest.MonkeyPatch) -> list:
    """Record assignment-notification jobs instead of sending them to Redis.

    API tests must not push real messages onto the broker (a running dev worker
    would pick them up). Tests that need the notification row run the delivery
    themselves with the recorded assignment-history ids.
    """
    import app.services.task_service as task_service

    calls: list = []

    async def _record(assignment_history_id):
        calls.append(assignment_history_id)
        return True

    monkeypatch.setattr(task_service, "enqueue_assignment_notification", _record)
    return calls
