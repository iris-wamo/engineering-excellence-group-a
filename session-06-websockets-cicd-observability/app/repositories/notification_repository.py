from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.notification import Notification


class NotificationRepository:
    """Repository handling database operations for the Notification entity."""

    @staticmethod
    async def insert_for_assignment_if_absent(
        db: AsyncSession,
        *,
        assignment_history_id: UUID,
        recipient_id: UUID,
        task_id: UUID,
        message: str,
        type: str = "task_assignment",
    ) -> UUID | None:
        """Insert the notification for an assignment unless one already exists.

        ``ON CONFLICT DO NOTHING`` on the unique ``assignment_history_id`` makes
        this safe under concurrent or repeated delivery: the database, not a
        lookup, decides. Returns the new id, or ``None`` when a notification for
        this assignment already existed. Does not commit.
        """
        stmt = (
            pg_insert(Notification)
            .values(
                id=uuid4(),
                assignment_history_id=assignment_history_id,
                recipient_id=recipient_id,
                task_id=task_id,
                type=type,
                message=message,
                is_read=False,
                created_at=datetime.now(UTC).replace(tzinfo=None),
            )
            .on_conflict_do_nothing(constraint="uq_notification_assignment_history_id")
            .returning(Notification.id)
        )
        result = await db.execute(stmt)
        return result.scalar_one_or_none()

    @staticmethod
    async def insert_user_notification(
        db: AsyncSession,
        *,
        recipient_id: UUID,
        type: str,
        message: str,
        created_at: datetime,
    ) -> UUID:
        """Insert a notification not tied to a task (task_id NULL). No commit."""
        stmt = (
            pg_insert(Notification)
            .values(
                id=uuid4(),
                recipient_id=recipient_id,
                task_id=None,
                type=type,
                message=message,
                is_read=False,
                created_at=created_at,
            )
            .returning(Notification.id)
        )
        result = await db.execute(stmt)
        return result.scalar_one()

    @staticmethod
    async def get_by_assignment_history_id(
        db: AsyncSession, assignment_history_id: UUID
    ) -> Notification | None:
        """Fetch the notification written for one assignment, if any."""
        result = await db.execute(
            select(Notification).where(
                Notification.assignment_history_id == assignment_history_id
            )
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def get_by_id(db: AsyncSession, notification_id: UUID) -> Notification | None:
        """Fetch notification by UUID primary key."""
        result = await db.execute(
            select(Notification).where(Notification.id == notification_id)
        )
        return result.scalar_one_or_none()

    @staticmethod
    async def get_by_task_id(db: AsyncSession, task_id: UUID) -> list[Notification]:
        """Fetch all notifications related to a given task, ordered chronologically descending."""
        stmt = (
            select(Notification)
            .where(Notification.task_id == task_id)
            .order_by(Notification.created_at.desc())
        )
        result = await db.execute(stmt)
        return list(result.scalars().all())

    @staticmethod
    async def get_by_recipient_id(
        db: AsyncSession, recipient_id: UUID
    ) -> list[Notification]:
        """Fetch all notifications for a given recipient user, ordered chronologically descending."""
        stmt = (
            select(Notification)
            .where(Notification.recipient_id == recipient_id)
            .order_by(Notification.created_at.desc())
        )
        result = await db.execute(stmt)
        return list(result.scalars().all())
