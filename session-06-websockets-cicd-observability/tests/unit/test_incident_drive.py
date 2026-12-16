from __future__ import annotations

from scripts.incident_drive import Run, summarize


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
