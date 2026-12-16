"""The transaction helper commits on success and rolls back on any error.

Uses a stand-in session, so no database is needed: what matters is which of
commit/rollback is called, and that the original error reaches the caller.
"""

from __future__ import annotations

from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.connect_args import connect_args
from app.db.database import engine
from app.db.transaction import transaction


class _FakeSession:
    def __init__(self, *, fail_commit: bool = False) -> None:
        self.calls: list[str] = []
        self._fail_commit = fail_commit

    async def commit(self) -> None:
        self.calls.append("commit")
        if self._fail_commit:
            raise RuntimeError("commit failed")

    async def rollback(self) -> None:
        self.calls.append("rollback")


def _session(fake: _FakeSession) -> AsyncSession:
    return cast(AsyncSession, fake)


@pytest.mark.asyncio
async def test_commits_when_the_block_succeeds() -> None:
    fake = _FakeSession()
    async with transaction(_session(fake)) as db:
        assert db is fake
    assert fake.calls == ["commit"]


@pytest.mark.asyncio
async def test_rolls_back_and_reraises_when_the_block_fails() -> None:
    fake = _FakeSession()
    with pytest.raises(ValueError, match="boom"):
        async with transaction(_session(fake)):
            raise ValueError("boom")
    assert fake.calls == ["rollback"]


@pytest.mark.asyncio
async def test_rolls_back_when_commit_itself_fails() -> None:
    # e.g. a unique or foreign-key violation only detected at COMMIT
    fake = _FakeSession(fail_commit=True)
    with pytest.raises(RuntimeError, match="commit failed"):
        async with transaction(_session(fake)):
            pass
    assert fake.calls == ["commit", "rollback"]


def test_api_engine_checks_connections_and_uses_the_configured_pool() -> None:
    pool: Any = engine.pool
    assert pool._pre_ping is True
    assert pool.size() == settings.DB_POOL_SIZE
    assert pool._max_overflow == settings.DB_MAX_OVERFLOW
    assert pool._recycle == settings.DB_POOL_RECYCLE_SECONDS


def test_connections_are_named_and_statements_capped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "DB_STATEMENT_TIMEOUT_MS", 5000)
    server_settings = connect_args("taskflow-api")["server_settings"]
    assert server_settings == {
        "application_name": "taskflow-api",
        "statement_timeout": "5000",
    }


def test_statement_timeout_can_be_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "DB_STATEMENT_TIMEOUT_MS", 0)
    server_settings = connect_args("taskflow-worker")["server_settings"]
    assert "statement_timeout" not in server_settings
