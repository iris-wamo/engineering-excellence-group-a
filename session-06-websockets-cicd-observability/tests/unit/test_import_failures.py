"""Raw-import failures: bad input is reported, DB errors are not leaked, and
bugs surface as errors instead of looking like a failed import."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import OperationalError

from app.schemas.import_schema import RawImportStatus, RawTaskImportRequest
from app.services import import_service
from app.services.import_service import ImportNormalizationError, ImportService

REQUEST = RawTaskImportRequest(
    source="csv",
    payload={
        "title": "Task",
        "project_title": "Project",
        "assignee_email": "dev@example.com",
        "priority": "high",
    },
)


@pytest.fixture
def failures(monkeypatch) -> list[str]:
    """Stub Mongo; return the failure reasons written to the raw document."""
    reasons: list[str] = []

    async def mark_failed(*, failure_reason, **_):
        reasons.append(failure_reason)

    monkeypatch.setattr(
        ImportService, "_store_raw_payload", AsyncMock(return_value="64b0" * 6)
    )
    monkeypatch.setattr(ImportService, "_mark_import_failed", mark_failed)
    return reasons


def _failing_lookup(monkeypatch, error: Exception) -> None:
    monkeypatch.setattr(
        ImportService, "_find_project_by_title", AsyncMock(side_effect=error)
    )


def _db() -> SimpleNamespace:
    return SimpleNamespace(rollback=AsyncMock())


@pytest.mark.asyncio
async def test_bad_input_is_reported_to_the_caller(monkeypatch, failures):
    _failing_lookup(monkeypatch, ImportNormalizationError("Project 'X' was not found"))
    db = _db()

    response = await ImportService.process_raw_import(db, None, REQUEST)  # type: ignore[arg-type]

    assert response.processed_status == RawImportStatus.FAILED
    assert response.error_message == "Project 'X' was not found"
    assert failures == ["Project 'X' was not found"]
    db.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_database_error_text_is_not_returned(monkeypatch, failures):
    _failing_lookup(
        monkeypatch,
        OperationalError("SELECT secret_column FROM project", {}, Exception("boom")),
    )

    response = await ImportService.process_raw_import(_db(), None, REQUEST)  # type: ignore[arg-type]

    assert response.processed_status == RawImportStatus.FAILED
    assert response.error_message == import_service.IMPORT_DB_FAILURE_REASON
    assert "secret_column" not in (response.error_message or "")
    assert failures == [import_service.IMPORT_DB_FAILURE_REASON]


@pytest.mark.asyncio
async def test_a_bug_is_raised_after_marking_the_import_failed(monkeypatch, failures):
    _failing_lookup(monkeypatch, KeyError("bug"))
    db = _db()

    with pytest.raises(KeyError):
        await ImportService.process_raw_import(db, None, REQUEST)  # type: ignore[arg-type]

    assert failures == [import_service.IMPORT_INTERNAL_FAILURE_REASON]
    db.rollback.assert_awaited_once()
