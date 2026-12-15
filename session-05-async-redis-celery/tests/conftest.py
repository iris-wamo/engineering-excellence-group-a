"""Shared pytest setup.

Settings require JWT_SECRET_KEY; give the test run a fixed one before any
``app`` module is imported, unless the environment already provides one.
"""

import os

import pytest

os.environ.setdefault(
    "JWT_SECRET_KEY", "test-only-jwt-secret-key-not-for-production-use-0123456789"
)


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
