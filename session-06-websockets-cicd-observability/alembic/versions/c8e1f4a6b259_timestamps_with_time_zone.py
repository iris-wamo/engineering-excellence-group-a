"""Store every timestamp as timestamptz (UTC).

The naive columns always held UTC (the code wrote datetime.now(UTC) with the
zone stripped), so ``AT TIME ZONE 'UTC'`` keeps each instant exactly; the
result does not depend on the server's or session's time zone.

Each ALTER rewrites its table under an ACCESS EXCLUSIVE lock. Fine for these
table sizes; on a large production table this would be done in batches.

Revision ID: c8e1f4a6b259
Revises: b3f6d2a8c417
"""

from alembic import op

revision = "c8e1f4a6b259"
down_revision = "b3f6d2a8c417"
branch_labels = None
depends_on = None

COLUMNS = (
    ("activity_log", "created_at"),
    ("notification", "created_at"),
    ("notification_reminder", "window_start"),
    ("notification_reminder", "oldest_unread_at"),
    ("notification_reminder", "created_at"),
    ("project", "deadline"),
    ("task", "deadline"),
    ("task", "created_at"),
    ("task", "updated_at"),
    ("task_assignment_history", "created_at"),
    ("task_status_history", "created_at"),
)


def upgrade() -> None:
    for table, column in COLUMNS:
        op.execute(
            f'ALTER TABLE "{table}" ALTER COLUMN "{column}" '
            f"TYPE TIMESTAMP WITH TIME ZONE USING \"{column}\" AT TIME ZONE 'UTC'"
        )


def downgrade() -> None:
    for table, column in COLUMNS:
        op.execute(
            f'ALTER TABLE "{table}" ALTER COLUMN "{column}" '
            f"TYPE TIMESTAMP WITHOUT TIME ZONE USING \"{column}\" AT TIME ZONE 'UTC'"
        )
