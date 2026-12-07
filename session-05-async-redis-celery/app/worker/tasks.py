"""Celery tasks."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from celery import Task
from celery.utils.log import get_task_logger
from pydantic import BaseModel, ValidationError
from sqlalchemy import text
from sqlalchemy.exc import InterfaceError, OperationalError

from app.core.config import settings
from app.services.notification_service import (
    PermanentNotificationError,
    TransientNotificationError,
    deliver_assignment_notification,
)
from app.worker.celery_app import celery_app
from app.worker.db import WorkerSessionLocal, run_async

logger = get_task_logger(__name__)


@celery_app.task(name="taskflow.ping")
def ping() -> str:
    """Round-trip check: client -> broker -> worker -> result backend."""
    return "pong"


async def _select_one() -> int:
    async with WorkerSessionLocal() as session:
        result = await session.execute(text("SELECT 1"))
        return int(result.scalar_one())


@celery_app.task(name="taskflow.db_ping")
def db_ping() -> int:
    """Check that the worker's own session factory reaches PostgreSQL."""
    return run_async(_select_one())


# Errors worth retrying: the next attempt can succeed once the DB or network
# recovers. OSError covers ConnectionError and TimeoutError. IntegrityError and
# other DBAPIError subclasses are deliberately absent: they will fail again.
TRANSIENT_ERRORS: tuple[type[BaseException], ...] = (
    TransientNotificationError,
    OperationalError,
    InterfaceError,
    OSError,
)


class AssignmentNotificationJob(BaseModel):
    """Job arguments, validated before any work (bad input is permanent)."""

    assignment_history_id: UUID


@celery_app.task(
    bind=True,
    name="taskflow.send_assignment_notification",
    autoretry_for=TRANSIENT_ERRORS,
    retry_backoff=True,  # 1s, 2s, 4s, 8s, 16s ...
    retry_backoff_max=60,
    retry_jitter=True,  # random delay in [0, backoff] so retries don't stampede
    max_retries=5,  # 1 attempt + 5 retries, then FAILURE
)
def send_assignment_notification(
    self: Task, assignment_history_id: str
) -> dict[str, Any]:
    """Write the notification for one assignment. Idempotent per history id."""
    attempt = self.request.retries + 1
    try:
        job = AssignmentNotificationJob(assignment_history_id=assignment_history_id)
    except ValidationError as exc:
        logger.error(
            "assignment notification %s: invalid job arguments, not retrying: %s",
            assignment_history_id,
            exc.errors(include_url=False),
        )
        return _result("skipped", assignment_history_id, attempt, reason="invalid")

    logger.info(
        "assignment notification %s: attempt %d/%d",
        assignment_history_id,
        attempt,
        (self.max_retries or 0) + 1,
    )

    fail_first_n = settings.NOTIFICATION_FAIL_FIRST_N
    if self.request.retries < fail_first_n:
        logger.warning(
            "assignment notification %s: simulated transient failure "
            "(NOTIFICATION_FAIL_FIRST_N=%d, attempt %d) -> will retry",
            assignment_history_id,
            fail_first_n,
            attempt,
        )
        raise TransientNotificationError(
            f"simulated transient failure on attempt {attempt}"
        )

    try:
        result = run_async(
            deliver_assignment_notification(
                WorkerSessionLocal, job.assignment_history_id
            )
        )
    except PermanentNotificationError as exc:
        logger.error(
            "assignment notification %s: permanent failure, not retrying: %s",
            assignment_history_id,
            exc,
        )
        return _result("skipped", assignment_history_id, attempt, reason=str(exc))

    logger.info(
        "assignment notification %s: %s (notification_id=%s, attempt %d)",
        assignment_history_id,
        result.outcome.value,
        result.notification_id,
        attempt,
    )
    return _result(
        result.outcome.value,
        assignment_history_id,
        attempt,
        notification_id=str(result.notification_id) if result.notification_id else None,
    )


def _result(
    status: str, assignment_history_id: str, attempt: int, **extra: Any
) -> dict[str, Any]:
    return {
        "status": status,
        "assignment_history_id": assignment_history_id,
        "attempts": attempt,
        **extra,
    }
