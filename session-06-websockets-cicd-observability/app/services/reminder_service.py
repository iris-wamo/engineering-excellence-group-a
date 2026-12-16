"""Unread-notification reminders (S5-10).

Finds users with notifications unread for longer than a threshold and sends
each one reminder notification, at most once per user per fixed time window.

Idempotency lives in the database, not in this code: the reminder row and its
notification are written in one short transaction, and the unique
(user_id, window_start) constraint makes a second insert a no-op that rolls
the notification back with it. Reruns, overlapping runs, or two Beats can
therefore never remind a user twice in a window.

No Celery or Redis here: the task in ``app.worker.tasks`` adds the lock.
"""

from __future__ import annotations

import enum
import logging
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.types import as_utc
from app.repositories.notification_repository import NotificationRepository
from app.repositories.reminder_repository import ReminderCandidate, ReminderRepository

logger = logging.getLogger("taskflow.reminders")

REMINDER_NOTIFICATION_TYPE = "unread_reminder"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class ReminderOutcome(enum.StrEnum):
    SENT = "sent"
    DUPLICATE = "duplicate"
    FAILED = "failed"


@dataclass(frozen=True)
class ReminderConfig:
    threshold: timedelta
    window: timedelta
    max_age: timedelta
    batch_size: int

    @classmethod
    def from_settings(cls) -> ReminderConfig:
        return cls(
            threshold=timedelta(seconds=settings.UNREAD_REMINDER_THRESHOLD_SECONDS),
            window=timedelta(seconds=settings.UNREAD_REMINDER_WINDOW_SECONDS),
            max_age=timedelta(seconds=settings.UNREAD_REMINDER_MAX_AGE_SECONDS),
            batch_size=settings.UNREAD_REMINDER_BATCH_SIZE,
        )


@dataclass
class RunSummary:
    window_start: datetime
    cutoff: datetime
    candidates: int = 0
    sent: int = 0
    duplicates: int = 0
    failed: int = 0
    batches: int = 0
    sent_user_ids: list[UUID] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        """JSON-safe counts for the task result (user ids left out: unbounded)."""
        data = asdict(self)
        data.pop("sent_user_ids")
        data["window_start"] = self.window_start.isoformat()
        data["cutoff"] = self.cutoff.isoformat()
        return data


def window_start_for(now: datetime, window: timedelta) -> datetime:
    """Start of the fixed, epoch-aligned window containing ``now`` (aware UTC).

    A naive ``now`` is taken to be UTC.

    Fixed buckets give every run in the same window the same key, which is
    what lets a unique constraint enforce "one per window" atomically.
    """
    return _EPOCH + ((as_utc(now) - _EPOCH) // window) * window


def reminder_message(unread_count: int, oldest_unread_at: datetime) -> str:
    noun = "notification" if unread_count == 1 else "notifications"
    return (
        f"You have {unread_count} unread {noun}; the oldest is from "
        f"{as_utc(oldest_unread_at):%Y-%m-%d %H:%M} UTC."
    )


async def _remind_one(
    session_factory: Callable[[], Any],
    candidate: ReminderCandidate,
    *,
    window_start: datetime,
    now: datetime,
) -> ReminderOutcome:
    """One user, one short transaction: notification + reminder row, or neither."""
    session: AsyncSession
    async with session_factory() as session:
        try:
            notification_id = await NotificationRepository.insert_user_notification(
                session,
                recipient_id=candidate.user_id,
                type=REMINDER_NOTIFICATION_TYPE,
                message=reminder_message(
                    candidate.unread_count, candidate.oldest_unread_at
                ),
                created_at=now,
            )
            claimed = await ReminderRepository.claim_window(
                session,
                user_id=candidate.user_id,
                window_start=window_start,
                notification_id=notification_id,
                unread_count=candidate.unread_count,
                oldest_unread_at=candidate.oldest_unread_at,
                created_at=now,
            )
            if claimed is None:
                # Another run already reminded this user in this window:
                # drop our notification with the transaction.
                await session.rollback()
                return ReminderOutcome.DUPLICATE
            await session.commit()
            return ReminderOutcome.SENT
        except IntegrityError as exc:
            # FK violation: the user was deleted after the scan. Skip them.
            await session.rollback()
            logger.warning(
                "unread_reminders event=user_failed user_id=%s error=%r",
                candidate.user_id,
                exc.orig,
            )
            return ReminderOutcome.FAILED


async def run_unread_reminders(
    session_factory: Callable[[], Any],
    *,
    now: datetime,
    config: ReminderConfig,
) -> RunSummary:
    """Remind every eligible user once for the window containing ``now``.

    ``now`` is UTC; a naive value is taken to be UTC.
    Database connection errors propagate so the run fails visibly; whatever
    was committed stays committed, and the next run continues idempotently.
    """
    now = as_utc(now)
    window_start = window_start_for(now, config.window)
    cutoff = now - config.threshold
    oldest_allowed = now - config.max_age
    summary = RunSummary(window_start=window_start, cutoff=cutoff)

    after: UUID | None = None
    while True:
        session: AsyncSession
        async with session_factory() as session:
            batch = await ReminderRepository.find_candidates(
                session,
                cutoff=cutoff,
                oldest_allowed=oldest_allowed,
                window_start=window_start,
                exclude_types=(REMINDER_NOTIFICATION_TYPE,),
                after_user_id=after,
                limit=config.batch_size,
            )
        if not batch:
            break
        summary.batches += 1
        summary.candidates += len(batch)
        for candidate in batch:
            outcome = await _remind_one(
                session_factory, candidate, window_start=window_start, now=now
            )
            if outcome is ReminderOutcome.SENT:
                summary.sent += 1
                summary.sent_user_ids.append(candidate.user_id)
            elif outcome is ReminderOutcome.DUPLICATE:
                summary.duplicates += 1
            else:
                summary.failed += 1
        after = batch[-1].user_id
        if len(batch) < config.batch_size:
            break
    return summary
