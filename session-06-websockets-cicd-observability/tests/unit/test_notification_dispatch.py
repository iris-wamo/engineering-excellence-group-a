"""S5-09: enqueueing the assignment notification job from the API.

No broker needed: ``.delay`` is replaced so these tests check the contract
(what is sent, and that broker failures never raise into the request).
"""

from __future__ import annotations

import time
import uuid

import pytest
from kombu.exceptions import OperationalError as KombuOperationalError

import app.worker.dispatch as dispatch


@pytest.mark.asyncio
async def test_enqueue_sends_history_id_as_json_string(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple] = []
    monkeypatch.setattr(
        dispatch.send_assignment_notification, "delay", lambda *a: sent.append(a)
    )
    history_id = uuid.uuid4()

    assert await dispatch.enqueue_assignment_notification(history_id) is True
    # IDs only, as a string: the broker is JSON-only
    assert sent == [(str(history_id),)]


@pytest.mark.asyncio
async def test_enqueue_returns_false_when_broker_is_down(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def _down(*_a: object) -> None:
        raise KombuOperationalError("Error 61 connecting to redis. Connection refused.")

    monkeypatch.setattr(dispatch.send_assignment_notification, "delay", _down)
    history_id = uuid.uuid4()

    with caplog.at_level("ERROR", logger="taskflow.worker.dispatch"):
        assert await dispatch.enqueue_assignment_notification(history_id) is False
    assert f"{history_id} NOT queued" in caplog.text


@pytest.mark.asyncio
async def test_enqueue_gives_up_when_broker_hangs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hanging publish can't hold the request longer than the timeout."""
    monkeypatch.setattr(dispatch, "ENQUEUE_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(
        dispatch.send_assignment_notification, "delay", lambda *_a: time.sleep(1)
    )

    start = time.perf_counter()
    assert await dispatch.enqueue_assignment_notification(uuid.uuid4()) is False
    assert time.perf_counter() - start < 0.5
