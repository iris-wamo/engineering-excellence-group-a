from __future__ import annotations

from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import settings
from app.db.connect_args import connect_args

if settings.DATABASE_URL is None:
    raise ValueError("DATABASE_URL is not configured")


database_url = settings.DATABASE_URL
engine: AsyncEngine = create_async_engine(
    database_url,
    echo=False,
    # Test each pooled connection before use: after a Postgres restart or
    # failover the pool would otherwise hand out dead connections (500s).
    pool_pre_ping=True,
    pool_size=settings.DB_POOL_SIZE,
    max_overflow=settings.DB_MAX_OVERFLOW,
    pool_timeout=settings.DB_POOL_TIMEOUT_SECONDS,
    pool_recycle=settings.DB_POOL_RECYCLE_SECONDS,
    connect_args=connect_args("taskflow-api"),
)

SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    expire_on_commit=False,
)


async def get_async_session() -> AsyncGenerator[AsyncSession, None]:
    async with AsyncSessionLocal() as session:
        yield session
