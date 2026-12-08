"""Link notifications to their assignment-history row, one notification each.

The assignment notification is now written by a retrying Celery job (S5-09).
Celery delivers at least once, so the same job can run twice. The unique
constraint makes the second insert a no-op instead of a duplicate notification.

The column is nullable: notifications written before this change, and any
future notification types, have no assignment-history row. PostgreSQL treats
NULLs as distinct, so they never collide with each other.

Revision ID: e5c3f8a1d920
Revises: d7b2a91c6e40
"""

import sqlalchemy as sa
from alembic import op

revision = "e5c3f8a1d920"
down_revision = "d7b2a91c6e40"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the nullable FK column and its unique constraint."""
    op.add_column(
        "notification",
        sa.Column("assignment_history_id", sa.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "notification_assignment_history_id_fkey",
        "notification",
        "task_assignment_history",
        ["assignment_history_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_unique_constraint(
        "uq_notification_assignment_history_id",
        "notification",
        ["assignment_history_id"],
    )


def downgrade() -> None:
    """Drop the constraint and FK before the column."""
    op.drop_constraint(
        "uq_notification_assignment_history_id", "notification", type_="unique"
    )
    op.drop_constraint(
        "notification_assignment_history_id_fkey", "notification", type_="foreignkey"
    )
    op.drop_column("notification", "assignment_history_id")
