from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import UUID, ForeignKey, Integer, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.types import UTCDateTime


class NotificationReminder(Base):
    """One unread-notification reminder sent to a user in one time window (S5-10).

    The unique (user_id, window_start) pair is the idempotency key: reruns,
    overlapping runs and a second Beat cannot remind the same user twice in
    the same window. Written in the same transaction as the reminder
    notification it points to, so the two never disagree.
    """

    __tablename__ = "notification_reminder"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "window_start", name="uq_notification_reminder_user_window"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False
    )
    # Start of the fixed, epoch-aligned window this reminder belongs to (UTC).
    window_start: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    notification_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("notification.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    unread_count: Mapped[int] = mapped_column(Integer, nullable=False)
    oldest_unread_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    def __repr__(self) -> str:
        return (
            f"<NotificationReminder(user_id={self.user_id}, "
            f"window_start={self.window_start})>"
        )
