"""Unread-notification reminders: tracking table, scan index, nullable task_id.

S5-10. ``notification_reminder`` records one reminder per user per window; its
unique (user_id, window_start) constraint is the idempotency key. A reminder is
about the user's notifications in general, not one task, so
``notification.task_id`` becomes nullable. The partial index serves the
reminder scan (unread rows only, grouped by recipient, filtered by age).

Revision ID: f2a7c4d81e35
Revises: e5c3f8a1d920
"""

import sqlalchemy as sa
from alembic import op

revision = "f2a7c4d81e35"
down_revision = "e5c3f8a1d920"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("notification", "task_id", existing_type=sa.UUID(), nullable=True)
    op.create_index(
        "ix_notification_unread_recipient_created",
        "notification",
        ["recipient_id", "created_at"],
        postgresql_where=sa.text("is_read = false"),
    )
    op.create_table(
        "notification_reminder",
        sa.Column("id", sa.UUID(), primary_key=True),
        sa.Column(
            "user_id",
            sa.UUID(),
            sa.ForeignKey("user.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("window_start", sa.DateTime(), nullable=False),
        sa.Column(
            "notification_id",
            sa.UUID(),
            sa.ForeignKey("notification.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("unread_count", sa.Integer(), nullable=False),
        sa.Column("oldest_unread_at", sa.DateTime(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "user_id", "window_start", name="uq_notification_reminder_user_window"
        ),
        sa.UniqueConstraint(
            "notification_id", name="notification_reminder_notification_id_key"
        ),
    )


def downgrade() -> None:
    op.drop_table("notification_reminder")
    op.drop_index("ix_notification_unread_recipient_created", table_name="notification")
    # Task-less notifications (reminders) cannot satisfy NOT NULL again.
    op.execute("DELETE FROM notification WHERE task_id IS NULL")
    op.alter_column("notification", "task_id", existing_type=sa.UUID(), nullable=False)
