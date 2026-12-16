from __future__ import annotations

import uuid
from typing import Any

import pytest

from scripts.incident_drive import TASK_BATCH, Run, Seed, summarize


class _FakeSession:
    """Stands in for an AsyncSession: gives each added row an id, counts commits."""

    def __init__(self, inserted: list[int]) -> None:
        self.inserted = inserted

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None

    def add_all(self, rows: list[Any]) -> None:
        for row in rows:
            row.id = uuid.uuid4()
        self.inserted.append(len(rows))

    async def commit(self) -> None:
        return None


def _seed(inserted: list[int]) -> Seed:
    return Seed(
        project_id=uuid.uuid4(),
        owner_id=uuid.uuid4(),
        owner_token="token",
        member_id=uuid.uuid4(),
        engine=None,  # type: ignore[arg-type]
        factory=lambda: _FakeSession(inserted),  # type: ignore[arg-type]
        label="test",
    )


@pytest.mark.asyncio
async def test_tasks_are_created_in_batches_as_the_run_needs_them():
    inserted: list[int] = []
    seed = _seed(inserted)

    ids = [await seed.next_task() for _ in range(TASK_BATCH + 1)]

    # One task per round, never reused, and only two batches for 51 rounds
    # (an open-ended run must not insert everything up front)
    assert len(set(ids)) == TASK_BATCH + 1
    assert inserted == [TASK_BATCH, TASK_BATCH]
    assert seed.created == 2 * TASK_BATCH


def _tick(t: float, phase: str, healthy: bool) -> dict:
    return {
        "t": t,
        "phase": phase,
        "summary_ms": 7.0 if healthy else 300.0,
        "summary_cache": "HIT" if healthy else "MISS",
        "status_update": 200,
        "ws_delivered": healthy,
        "assign": 200,
        "notification_queued": healthy,
        "ready": 200 if healthy else 503,
    }


def test_summarize_counts_phases_and_measures_break_and_recovery():
    run = Run()
    run.ticks = [
        _tick(0, "baseline", True),
        _tick(2, "baseline", True),
        _tick(4, "outage", False),
        _tick(6, "outage", False),
        _tick(8, "recovery", True),
        _tick(10, "recovery", True),
    ]
    run.ticks[4]["ws_delivered"] = False
    run.marks = {"fault_injected": 3.5, "restored": 7.5}
    run.metrics = {
        "start": {"ws_messages_sent_total": 0},
        "fault_injected": {"ws_messages_sent_total": 4},
        "restored": {"ws_messages_sent_total": 4},
        "end": {"ws_messages_sent_total": 6},
    }

    report = summarize(run, scrape_interval=15, alert_for=60)

    assert report["phases"]["outage"]["status_update_2xx"] == 2
    assert report["phases"]["outage"]["ws_delivered"] == 0
    assert report["phases"]["outage"]["ready_200"] == 0
    assert report["phases"]["outage"]["summary_ms_p50"] == 300.0
    assert report["timeline"]["readiness_broken_after_s"] == 0.5
    assert report["timeline"]["readiness_restored_after_s"] == 0.5
    assert report["timeline"]["ws_delivery_restored_after_s"] == 2.5
    assert report["detection"] == {
        "alert": "TaskflowApiNotReady",
        "rule": "probe_success == 0 for 60s",
        "readiness_failed_after_s": 0.5,
        "fires_earliest_after_s": 60.5,
        "fires_latest_after_s": 90.5,
    }
    assert report["metric_deltas"]["ws_messages_sent_total"] == {
        "baseline": 4,
        "outage": 0,
        "recovery": 2,
    }


def test_summarize_without_fault_has_no_detection():
    run = Run()
    run.ticks = [_tick(0, "baseline", True)]

    report = summarize(run, scrape_interval=15, alert_for=60)

    assert report["detection"] is None
    assert report["phases"]["baseline"]["ticks"] == 1
