from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import and_, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.notification import Notification
from app.models.notification_reminder import NotificationReminder


@dataclass(frozen=True)
class ReminderCandidate:
    user_id: UUID
    unread_count: int
    oldest_unread_at: datetime


class ReminderRepository:
    """Queries for unread-notification reminders (S5-10)."""

    @staticmethod
    async def find_candidates(
        db: AsyncSession,
        *,
        cutoff: datetime,
        oldest_allowed: datetime,
        window_start: datetime,
        exclude_types: tuple[str, ...],
        after_user_id: UUID | None,
        limit: int,
    ) -> list[ReminderCandidate]:
        """Users with notifications unread since before ``cutoff``.

        Counts unread rows created in ``[oldest_allowed, cutoff)``, skips users
        already reminded in ``window_start`` (an optimisation only: the unique
        constraint is what guarantees one reminder), and pages by user id
        (keyset pagination, stable under concurrent inserts). Served by the
        partial index ``ix_notification_unread_recipient_created``.
        """
        already_reminded = (
            select(NotificationReminder.id)
            .where(
                and_(
                    NotificationReminder.user_id == Notification.recipient_id,
                    NotificationReminder.window_start == window_start,
                )
            )
            .exists()
        )
        stmt = (
            select(
                Notification.recipient_id,
                func.count(Notification.id),
                func.min(Notification.created_at),
            )
            .where(
                Notification.is_read.is_(False),
                Notification.created_at < cutoff,
                Notification.created_at >= oldest_allowed,
                Notification.type.not_in(exclude_types),
                ~already_reminded,
            )
            .group_by(Notification.recipient_id)
            .order_by(Notification.recipient_id)
            .limit(limit)
        )
        if after_user_id is not None:
            stmt = stmt.where(Notification.recipient_id > after_user_id)
        rows = await db.execute(stmt)
        return [
            ReminderCandidate(
                user_id=r[0], unread_count=int(r[1]), oldest_unread_at=r[2]
            )
            for r in rows.all()
        ]

    @staticmethod
    async def claim_window(
        db: AsyncSession,
        *,
        user_id: UUID,
        window_start: datetime,
        notification_id: UUID,
        unread_count: int,
        oldest_unread_at: datetime,
        created_at: datetime,
    ) -> UUID | None:
        """Record the reminder unless this user already has one in the window.

        ``ON CONFLICT DO NOTHING`` on (user_id, window_start): when two runs
        race, the second waits for the first to commit, then gets ``None``.
        Does not commit.
        """
        stmt = (
            pg_insert(NotificationReminder)
            .values(
                id=uuid4(),
                user_id=user_id,
                window_start=window_start,
                notification_id=notification_id,
                unread_count=unread_count,
                oldest_unread_at=oldest_unread_at,
                created_at=created_at,
            )
            .on_conflict_do_nothing(constraint="uq_notification_reminder_user_window")
            .returning(NotificationReminder.id)
        )
        result = await db.execute(stmt)
        return result.scalar_one_or_none()

    @staticmethod
    async def get_for_user(
        db: AsyncSession, user_id: UUID
    ) -> list[NotificationReminder]:
        rows = await db.execute(
            select(NotificationReminder)
            .where(NotificationReminder.user_id == user_id)
            .order_by(NotificationReminder.window_start)
        )
        return list(rows.scalars().all())
