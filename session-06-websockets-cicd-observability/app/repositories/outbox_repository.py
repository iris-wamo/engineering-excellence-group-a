from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.outbox_event import OutboxEvent

LAST_ERROR_MAX_LENGTH = 500


class OutboxRepository:
    @staticmethod
    def stage(
        db: AsyncSession,
        *,
        topic: str,
        payload: dict[str, Any],
        event_id: UUID | None = None,
    ) -> OutboxEvent:
        """Stage an outbox row; it commits (or rolls back) with the caller's writes."""
        row = OutboxEvent(id=event_id or uuid4(), topic=topic, payload=payload)
        db.add(row)
        return row

    @staticmethod
    async def mark_published(db: AsyncSession, ids: Sequence[UUID]) -> None:
        if not ids:
            return
        await db.execute(
            update(OutboxEvent)
            .where(OutboxEvent.id.in_(ids), OutboxEvent.published_at.is_(None))
            .values(published_at=func.now())
        )

    @staticmethod
    async def claim_unpublished(
        db: AsyncSession, *, created_before: datetime, limit: int
    ) -> list[OutboxEvent]:
        """Lock up to ``limit`` unsent rows, oldest first.

        ``SKIP LOCKED`` lets two relay runs overlap safely: each one takes
        different rows instead of waiting for, or re-sending, the other's.
        """
        result = await db.execute(
            select(OutboxEvent)
            .where(
                OutboxEvent.published_at.is_(None),
                OutboxEvent.created_at <= created_before,
            )
            .order_by(OutboxEvent.created_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return list(result.scalars().all())

    @staticmethod
    def record_failure(row: OutboxEvent, error: str) -> None:
        row.attempts += 1
        row.last_error = error[:LAST_ERROR_MAX_LENGTH]

    @staticmethod
    async def purge_published(db: AsyncSession, *, published_before: datetime) -> int:
        result = await db.execute(
            delete(OutboxEvent).where(OutboxEvent.published_at < published_before)
        )
        return int(getattr(result, "rowcount", 0) or 0)

    @staticmethod
    async def count_unpublished(db: AsyncSession) -> int:
        result = await db.execute(
            select(func.count())
            .select_from(OutboxEvent)
            .where(OutboxEvent.published_at.is_(None))
        )
        return int(result.scalar_one())
