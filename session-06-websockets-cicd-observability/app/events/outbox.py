"""Transactional outbox for task events and assignment notifications.

Write path (API, inside the business transaction)::

    async with transaction(db):
        ...business writes...
        stage_task_event(db, event)
        stage_assignment_notification(db, history.id)
    # after the commit: send right away, then mark_sent() what went out

Anything the request could not send (Redis or the broker down, process killed
between commit and send) stays unsent in ``outbox_event``. The relay
(``taskflow.relay_outbox``, run by Celery Beat) sends it later.

Delivery is at least once: if sending succeeds but marking the row fails, the
relay sends it again. Consumers already cope with that: a task event keeps the
same ``event_id`` (the outbox row id) and carries ``task_revision``, and the
notification job is idempotent per assignment-history id.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.transaction import transaction
from app.events.schemas import TaskEvent
from app.models.outbox_event import OutboxEvent
from app.repositories.outbox_repository import OutboxRepository

logger = logging.getLogger("taskflow.events.outbox")

TOPIC_TASK_EVENT = "task_event"
TOPIC_ASSIGNMENT_NOTIFICATION = "assignment_notification"

# Sends one row's payload; returns False (never raises) when it was not sent.
Sender = Callable[[OutboxEvent], Awaitable[bool]]


def stage_task_event(db: AsyncSession, event: TaskEvent) -> OutboxEvent:
    """Stage a task event; the row id is the event id, so a resend keeps it."""
    return OutboxRepository.stage(
        db,
        event_id=event.event_id,
        topic=TOPIC_TASK_EVENT,
        payload=event.model_dump(mode="json"),
    )


def stage_assignment_notification(
    db: AsyncSession, assignment_history_id: UUID
) -> OutboxEvent:
    return OutboxRepository.stage(
        db,
        topic=TOPIC_ASSIGNMENT_NOTIFICATION,
        payload={"assignment_history_id": str(assignment_history_id)},
    )


async def mark_sent(db: AsyncSession, ids: Sequence[UUID]) -> None:
    """Record rows the request already sent. Never raises.

    The business change is committed by now. If this update fails, the rows
    stay unsent and the relay sends them again (at least once), so a failure
    here must not turn a successful request into an error.
    """
    if not ids:
        return
    try:
        async with transaction(db):
            await OutboxRepository.mark_published(db, ids)
    except (SQLAlchemyError, OSError) as exc:
        logger.warning(
            "outbox rows not marked as sent; the relay will resend them: %r",
            exc,
            extra={"outbox_ids": [str(i) for i in ids]},
        )


@dataclass
class RelaySummary:
    sent: int = 0
    failed: int = 0
    purged: int = 0

    def as_dict(self) -> dict[str, int]:
        return {"sent": self.sent, "failed": self.failed, "purged": self.purged}


async def relay_unsent(
    session_factory: async_sessionmaker[AsyncSession],
    senders: Mapping[str, Sender],
    *,
    now: datetime,
    grace: timedelta,
    batch_size: int,
    retention: timedelta,
) -> RelaySummary:
    """Send unsent rows older than ``grace`` and purge old sent ones.

    ``grace`` leaves rows from in-flight requests to the request itself, so
    the normal path is sent once. The claimed rows stay locked until this
    transaction commits, so overlapping relay runs never send the same row.
    """
    summary = RelaySummary()
    async with session_factory() as db, transaction(db):
        rows = await OutboxRepository.claim_unpublished(
            db, created_before=now - grace, limit=batch_size
        )
        for row in rows:
            send = senders.get(row.topic)
            if send is None:
                OutboxRepository.record_failure(row, f"unknown topic {row.topic!r}")
                summary.failed += 1
                continue
            try:
                sent = await send(row)
            except Exception as exc:
                # Per-row isolation: one malformed row must not roll back the
                # whole batch, or it would block every row behind it forever.
                OutboxRepository.record_failure(row, f"{type(exc).__name__}: {exc}")
                summary.failed += 1
                continue
            if sent:
                row.published_at = now
                summary.sent += 1
            else:
                OutboxRepository.record_failure(row, "send failed")
                summary.failed += 1
        summary.purged = await OutboxRepository.purge_published(
            db, published_before=now - retention
        )
    if summary.failed:
        logger.warning("outbox relay: %d rows not sent", summary.failed)
    return summary
