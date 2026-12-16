"""Celery tasks."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from celery.utils.log import get_task_logger
from pydantic import BaseModel, ValidationError
from redis import Redis
from redis.asyncio import Redis as AsyncRedis
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import InterfaceError, OperationalError

from app.core.config import settings
from app.core.locks import RedisLock
from app.events.outbox import (
    TOPIC_ASSIGNMENT_NOTIFICATION,
    TOPIC_TASK_EVENT,
    RelaySummary,
    Sender,
    relay_unsent,
)
from app.events.publisher import publish_task_event
from app.events.schemas import TaskEvent
from app.models.outbox_event import OutboxEvent
from app.services.notification_service import (
    PermanentNotificationError,
    TransientNotificationError,
    deliver_assignment_notification,
)
from app.services.reminder_service import ReminderConfig, run_unread_reminders
from app.worker.celery_app import celery_app
from app.worker.db import WorkerSessionLocal, run_async
from app.worker.dead_letter import DeadLetterTask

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
    base=DeadLetterTask,
    name="taskflow.send_assignment_notification",
    autoretry_for=TRANSIENT_ERRORS,
    # After the last retry the job goes to the dead-letter list (on_failure).
    retried_errors=TRANSIENT_ERRORS,
    retry_backoff=True,  # 1s, 2s, 4s, 8s, 16s ...
    retry_backoff_max=60,
    retry_jitter=True,  # random delay in [0, backoff] so retries don't stampede
    max_retries=5,  # 1 attempt + 5 retries, then FAILURE
)
def send_assignment_notification(
    self: DeadLetterTask, assignment_history_id: str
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
        self.dead_letter("permanent", f"invalid job arguments: {exc.errors()}")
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
        self.dead_letter("permanent", exc)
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


# ---------------------------------------------------------------------------
# S5-10: periodic unread-notification reminders (scheduled by Celery Beat)
# ---------------------------------------------------------------------------

UNREAD_REMINDERS_LOCK_NAME = "unread_reminders"  # key: taskflow:lock:unread_reminders


def _utcnow() -> datetime:
    """Aware UTC. Patched in tests."""
    return datetime.now(UTC)


def lock_redis_client() -> Redis:
    """Sync client for the lock (app Redis DB, short timeouts). Patched in tests."""
    return Redis.from_url(
        settings.REDIS_URL,
        decode_responses=True,
        socket_connect_timeout=2,
        socket_timeout=2,
    )


@celery_app.task(name="taskflow.send_unread_reminders")
def send_unread_reminders() -> dict[str, Any]:
    """Remind users about notifications unread for longer than the threshold.

    Overlap-safe: only the run holding ``taskflow:lock:unread_reminders``
    works; any other run logs the skip and returns. No autoretry: Beat runs
    the job again next interval, and the work is idempotent anyway.
    """
    run_id = uuid4().hex[:8]
    client = lock_redis_client()
    try:
        lock = RedisLock(
            client,
            UNREAD_REMINDERS_LOCK_NAME,
            settings.UNREAD_REMINDER_LOCK_TTL_SECONDS,
        )
        try:
            acquired = lock.acquire()
        except RedisError as exc:
            # Fail closed: without the lock we can't rule out an overlapping
            # run. The DB constraint would still prevent duplicates, but the
            # next tick is a cheaper, safer retry.
            logger.error(
                "unread_reminders run_id=%s event=skipped reason=lock_unavailable "
                "key=%s error=%r",
                run_id,
                lock.key,
                exc,
            )
            return {"status": "skipped", "reason": "lock_unavailable", "run_id": run_id}
        if not acquired:
            logger.info(
                "unread_reminders run_id=%s event=skipped reason=lock_held key=%s",
                run_id,
                lock.key,
            )
            return {"status": "skipped", "reason": "lock_held", "run_id": run_id}

        logger.info(
            "unread_reminders run_id=%s event=started key=%s ttl=%ss",
            run_id,
            lock.key,
            lock.ttl_seconds,
        )
        started = time.perf_counter()
        try:
            summary = run_async(
                run_unread_reminders(
                    WorkerSessionLocal,
                    now=_utcnow(),
                    config=ReminderConfig.from_settings(),
                )
            )
        finally:
            if not lock.release():
                logger.warning(
                    "unread_reminders run_id=%s event=lock_not_released key=%s "
                    "(expired or Redis unreachable)",
                    run_id,
                    lock.key,
                )
        duration_ms = round((time.perf_counter() - started) * 1000, 1)
        logger.info(
            "unread_reminders run_id=%s event=completed candidates=%d sent=%d "
            "duplicates=%d failed=%d batches=%d window_start=%s duration_ms=%s",
            run_id,
            summary.candidates,
            summary.sent,
            summary.duplicates,
            summary.failed,
            summary.batches,
            summary.window_start.isoformat(),
            duration_ms,
        )
        return {
            "status": "completed",
            "run_id": run_id,
            "duration_ms": duration_ms,
            **summary.as_dict(),
        }
    finally:
        client.close()


def _outbox_senders(client: AsyncRedis) -> dict[str, Sender]:
    from app.worker.dispatch import enqueue_assignment_notification

    async def send_task_event(row: OutboxEvent) -> bool:
        return await publish_task_event(TaskEvent.model_validate(row.payload), client)

    async def send_notification(row: OutboxEvent) -> bool:
        return await enqueue_assignment_notification(
            UUID(row.payload["assignment_history_id"])
        )

    return {
        TOPIC_TASK_EVENT: send_task_event,
        TOPIC_ASSIGNMENT_NOTIFICATION: send_notification,
    }


async def _relay_outbox() -> RelaySummary:
    client = AsyncRedis.from_url(
        settings.REDIS_URL, socket_connect_timeout=2, socket_timeout=2
    )
    try:
        return await relay_unsent(
            WorkerSessionLocal,
            _outbox_senders(client),
            now=datetime.now(UTC),
            grace=timedelta(seconds=settings.OUTBOX_RELAY_GRACE_SECONDS),
            batch_size=settings.OUTBOX_RELAY_BATCH_SIZE,
            retention=timedelta(hours=settings.OUTBOX_RETENTION_HOURS),
        )
    finally:
        await client.aclose()


@celery_app.task(name="taskflow.relay_outbox")
def relay_outbox() -> dict[str, int]:
    """Send outbox rows the API could not send. Overlap-safe (SKIP LOCKED).

    No autoretry: Beat runs it again in OUTBOX_RELAY_INTERVAL_SECONDS, and
    unsent rows simply wait for that run.
    """
    summary = run_async(_relay_outbox())
    if summary.sent or summary.failed:
        logger.info(
            "outbox relay sent=%d failed=%d purged=%d",
            summary.sent,
            summary.failed,
            summary.purged,
        )
    return summary.as_dict()
