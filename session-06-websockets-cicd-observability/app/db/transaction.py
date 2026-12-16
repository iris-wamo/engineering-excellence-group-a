"""One place that owns commit and rollback for a unit of work."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession


@asynccontextmanager
async def transaction(session: AsyncSession) -> AsyncIterator[AsyncSession]:
    """Commit everything staged in the block, or roll all of it back.

    Usage::

        async with transaction(db):
            Repo.stage_create(db, ...)
            Repo.stage_update(db, ...)
        # committed here; any exception in the block rolled everything back

    ``session.begin()`` cannot be used for this: the read queries a service
    runs first (existence and permission checks) already started a transaction
    on the session, and ``begin()`` refuses to start a second one.
    """
    try:
        yield session
        await session.commit()
    except Exception:
        await session.rollback()
        raise
