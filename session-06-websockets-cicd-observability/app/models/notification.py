from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    UUID,
    Boolean,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.db.types import UTCDateTime

if TYPE_CHECKING:
    from app.models.task import Task
    from app.models.user import User


class Notification(Base):
    __tablename__ = "notification"
    # One notification per assignment: a redelivered Celery job cannot insert a
    # second row (S5-09). NULLs are distinct, so other notification types are
    # unaffected.
    __table_args__ = (
        UniqueConstraint(
            "assignment_history_id", name="uq_notification_assignment_history_id"
        ),
        # Unread-reminder scan (S5-10): only unread rows, grouped by recipient,
        # filtered by age.
        Index(
            "ix_notification_unread_recipient_created",
            "recipient_id",
            "created_at",
            postgresql_where=text("is_read = false"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    recipient_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("user.id", ondelete="CASCADE"), nullable=False
    )
    # NULL for user-level notifications such as unread reminders (S5-10).
    task_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("task.id", ondelete="CASCADE"), nullable=True
    )
    assignment_history_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("task_assignment_history.id", ondelete="CASCADE"),
        nullable=True,
    )
    type: Mapped[str] = mapped_column(String(255), nullable=False)
    message: Mapped[str] = mapped_column(String(1000), nullable=False)
    is_read: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=lambda: datetime.now(UTC),
    )

    # Relationships
    recipient: Mapped[User] = relationship(
        "User",
        foreign_keys=[recipient_id],
    )
    task: Mapped[Task | None] = relationship(
        "Task",
        back_populates="notifications",
    )

    def __repr__(self) -> str:
        return (
            f"<Notification(id={self.id}, recipient_id={self.recipient_id}, "
            f"type={self.type})>"
        )
