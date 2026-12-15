"""The migration graph must have exactly one head.

Two branches that each add a migration on top of the same parent both merge
cleanly in git, but leave Alembic with two heads: `alembic upgrade head` then
fails on every deploy. This catches it in the PR, before the merge, and needs
no database (it only reads the migration files).
"""

from __future__ import annotations

from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _scripts() -> ScriptDirectory:
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))
    return ScriptDirectory.from_config(config)


def test_migrations_have_a_single_head():
    heads = _scripts().get_heads()
    assert len(heads) == 1, (
        f"Alembic has {len(heads)} heads {sorted(heads)}. Rebase the newer "
        "migration onto the current head (set its down_revision), or add a "
        "merge migration with `alembic merge heads`."
    )


def test_every_migration_can_be_downgraded():
    """A release rollback may need `alembic downgrade`; it must exist."""
    missing = [
        script.revision
        for script in _scripts().walk_revisions()
        if not hasattr(script.module, "downgrade")
    ]
    assert not missing, f"Migrations without downgrade(): {missing}"
