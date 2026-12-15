"""Add an optimistic-locking revision to task resources.

Revision ID: a9c5e1d7f203
Revises: f2a7c4d81e35
"""

import sqlalchemy as sa
from alembic import op

revision = "a9c5e1d7f203"
down_revision = "f2a7c4d81e35"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "task",
        sa.Column(
            "revision",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("task", "revision")
