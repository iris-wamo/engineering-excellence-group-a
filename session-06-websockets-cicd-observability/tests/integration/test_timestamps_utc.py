"""Timestamps are stored as timestamptz and returned as UTC (#84).

Before, a deadline sent with an offset had the offset dropped, so
``10:00+05:00`` was stored as 10:00 (five hours late).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta, timezone

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.dependencies.deps import get_db
from app.core.config import settings
from app.db.types import UTCDateTime, as_utc
from app.main import app
from tests.auth_helpers import admin_headers, promote_to_manager
from tests.test_task_assignment import _create_project, _create_user

KARACHI = timezone(timedelta(hours=5))


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    engine = create_async_engine(settings.test_database_url)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def override_get_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as ac:
        ac.headers.update(await admin_headers(factory))
        yield ac
    app.dependency_overrides.clear()
    await engine.dispose()


def _instant(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    assert parsed.tzinfo is not None, f"{value!r} has no time zone"
    return parsed


@pytest.mark.asyncio
async def test_task_deadline_offset_is_converted_not_dropped(client: AsyncClient):
    project_id = await _create_project(client, await _create_user(client, "Lead"))

    response = await client.post(
        "/tasks",
        json={
            "title": "Offset deadline",
            "project_id": project_id,
            "priority": "high",
            "status": "todo",
            "deadline": "2026-01-01T10:00:00+05:00",
        },
    )
    assert response.status_code == 201
    stored = await client.get(f"/tasks/{response.json()['id']}")

    deadline = _instant(stored.json()["deadline"])
    assert deadline == datetime(2026, 1, 1, 5, tzinfo=UTC)
    assert _instant(stored.json()["created_at"]).utcoffset() == timedelta(0)


@pytest.mark.asyncio
async def test_project_deadline_offset_is_converted_not_dropped(client: AsyncClient):
    owner_id = await _create_user(client, "Owner")

    await promote_to_manager(client, owner_id)
    suffix = uuid.uuid4().hex[:8]

    response = await client.post(
        "/projects",
        json={
            "title": f"TZ {suffix}",
            "slug": f"tz-{suffix}",
            "priority": "LOW",
            "status": "ACTIVE",
            "owner_id": owner_id,
            "deadline": "2026-06-30T23:30:00-04:00",
        },
    )
    assert response.status_code == 201

    deadline = _instant(response.json()["deadline"])
    assert deadline == datetime(2026, 7, 1, 3, 30, tzinfo=UTC)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        # Naive values were always UTC in this codebase: tagged, not shifted.
        (datetime(2026, 1, 1, 10), datetime(2026, 1, 1, 10, tzinfo=UTC)),
        (datetime(2026, 1, 1, 10, tzinfo=KARACHI), datetime(2026, 1, 1, 5, tzinfo=UTC)),
        (datetime(2026, 1, 1, 10, tzinfo=UTC), datetime(2026, 1, 1, 10, tzinfo=UTC)),
    ],
)
def test_utc_datetime_never_hands_the_driver_a_naive_value(value, expected):
    bound = UTCDateTime().process_bind_param(value, None)  # type: ignore[arg-type]
    assert bound == expected
    assert bound.tzinfo is UTC
    assert as_utc(value) == expected


def test_utc_datetime_reads_back_aware_utc():
    read = UTCDateTime().process_result_value(
        datetime(2026, 1, 1, 10, tzinfo=KARACHI),
        None,  # type: ignore[arg-type]
    )
    assert read == datetime(2026, 1, 1, 5, tzinfo=UTC)
    assert read.tzinfo is UTC
    assert UTCDateTime().process_bind_param(None, None) is None  # type: ignore[arg-type]
