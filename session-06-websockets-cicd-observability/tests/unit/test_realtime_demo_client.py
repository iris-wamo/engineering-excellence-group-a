from __future__ import annotations

import json
import uuid

import httpx
import pytest

from scripts.realtime_demo import (
    ProjectTaskState,
    RealtimeProjectClient,
    reconnect_delay,
)


def _task(project_id: str, task_id: str, *, revision: int, status: str) -> dict:
    return {
        "id": task_id,
        "project_id": project_id,
        "revision": revision,
        "status": status,
        "assignee_id": None,
    }


def _event(
    project_id: str, task_id: str, *, revision: int, status: str, event_id: str
) -> dict:
    return {
        "event_id": event_id,
        "type": "task.status_changed",
        "task_revision": revision,
        "occurred_at": "2026-12-10T00:00:00Z",
        "task_id": task_id,
        "project_id": project_id,
        "data": {"to_status": status},
    }


def test_event_deduplication_and_stale_revision_guard():
    project_id, task_id = str(uuid.uuid4()), str(uuid.uuid4())
    state = ProjectTaskState(project_id)
    state.replace_snapshot([_task(project_id, task_id, revision=3, status="todo")])

    stale = _event(
        project_id, task_id, revision=2, status="in_progress", event_id="stale"
    )
    current = _event(
        project_id, task_id, revision=4, status="in_progress", event_id="current"
    )

    assert state.apply_event(stale) == "stale"
    assert state.apply_event(current) == "applied"
    assert state.apply_event(current) == "duplicate"
    assert state.tasks[task_id]["revision"] == 4
    assert state.tasks[task_id]["status"] == "in_progress"


def test_events_during_rest_recovery_are_reconciled_after_snapshot():
    project_id, task_id = str(uuid.uuid4()), str(uuid.uuid4())
    state = ProjectTaskState(project_id)
    state.begin_recovery()
    assert state.queue_event(
        _event(
            project_id,
            task_id,
            revision=2,
            status="in_progress",
            event_id="during-refresh",
        )
    )

    needs_another_snapshot = state.finish_recovery(
        [_task(project_id, task_id, revision=1, status="todo")]
    )

    assert not needs_another_snapshot
    assert state.tasks[task_id]["revision"] == 2
    assert state.tasks[task_id]["status"] == "in_progress"


def test_revision_gap_requests_authoritative_rest_recovery():
    project_id, task_id = str(uuid.uuid4()), str(uuid.uuid4())
    state = ProjectTaskState(project_id)
    state.replace_snapshot([_task(project_id, task_id, revision=1, status="todo")])

    outcome = state.apply_event(
        _event(
            project_id,
            task_id,
            revision=3,
            status="in_review",
            event_id="revision-gap",
        )
    )

    assert outcome == "refresh"
    assert state.tasks[task_id]["revision"] == 1
    assert state.tasks[task_id]["status"] == "todo"


def test_project_switch_discards_state_and_rejects_cross_project_events():
    project_id, other_project_id = str(uuid.uuid4()), str(uuid.uuid4())
    task_id = str(uuid.uuid4())
    state = ProjectTaskState(project_id)
    state.replace_snapshot([_task(project_id, task_id, revision=1, status="todo")])

    foreign_event = _event(
        other_project_id,
        task_id,
        revision=2,
        status="in_progress",
        event_id="foreign",
    )
    assert state.apply_event(foreign_event) == "other_project"

    state.switch_project(other_project_id)
    state.replace_snapshot(
        [
            _task(project_id, task_id, revision=1, status="todo"),
            _task(other_project_id, task_id, revision=2, status="in_review"),
        ]
    )
    assert list(state.tasks) == [task_id]
    assert state.tasks[task_id]["project_id"] == other_project_id
    assert not state.seen_event_ids


def test_reconnect_delay_uses_capped_exponential_backoff_with_jitter():
    def upper_bound(_lower: float, upper: float) -> float:
        return upper

    assert reconnect_delay(0, upper_bound) == 0.5
    assert reconnect_delay(1, upper_bound) == 1
    assert reconnect_delay(20, upper_bound) == 30


class _FakeSocket:
    close_code: int | None = None

    def __init__(self, event: dict):
        self.event = event
        self.sent: list[str] = []

    async def send(self, payload: str) -> None:
        self.sent.append(payload)

    async def recv(self) -> str:
        return json.dumps({"type": "subscribed"})

    def __aiter__(self):
        async def messages():
            yield json.dumps(self.event)

        return messages()

    async def close(self, *, code: int, reason: str) -> None:
        self.close_code = code
        self.close_reason = reason


class _FakeContext:
    def __init__(self, socket: _FakeSocket):
        self.socket = socket

    async def __aenter__(self) -> _FakeSocket:
        return self.socket

    async def __aexit__(self, *_args) -> None:
        return None


@pytest.mark.asyncio
async def test_client_reconnects_and_recovers_state_after_disconnect():
    project_id, task_id = str(uuid.uuid4()), str(uuid.uuid4())
    event = _event(
        project_id,
        task_id,
        revision=2,
        status="in_progress",
        event_id="after-reconnect",
    )
    socket = _FakeSocket(event)
    attempts = 0

    def connect_factory(*_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("simulated disconnect")
        return _FakeContext(socket)

    retries = []
    client: RealtimeProjectClient

    async def retry_wait(delay: float) -> None:
        retries.append(delay)
        if len(retries) == 2:
            client.stop()

    async def fetch_snapshot() -> list[dict]:
        return [_task(project_id, task_id, revision=1, status="todo")]

    output: list[str] = []
    async with httpx.AsyncClient() as http_client:
        client = RealtimeProjectClient(
            label="Test",
            project_id=project_id,
            token="test-token",
            origin="https://allowed.example",
            api_base_url="https://api.example",
            http_client=http_client,
            fetch_snapshot=fetch_snapshot,
            connect_factory=connect_factory,
            retry_wait=retry_wait,
            random_value=lambda _lower, upper: upper,
            output=output.append,
        )
        await client.run_forever()

    assert attempts == 2
    assert json.loads(socket.sent[0]) == {
        "type": "subscribe",
        "project_id": project_id,
    }
    assert retries == [0.5, 1.0]
    assert client.state.tasks[task_id]["revision"] == 2
    assert client.state.tasks[task_id]["status"] == "in_progress"
    assert any("recovered 1 tasks from REST" in line for line in output)


@pytest.mark.asyncio
async def test_logout_clears_token_and_project_state():
    project_id, task_id = str(uuid.uuid4()), str(uuid.uuid4())
    async with httpx.AsyncClient() as http_client:
        client = RealtimeProjectClient(
            label="Test",
            project_id=project_id,
            token="secret-test-token",
            origin="https://allowed.example",
            api_base_url="https://api.example",
            http_client=http_client,
        )
        client.state.replace_snapshot(
            [_task(project_id, task_id, revision=1, status="todo")]
        )
        client.state.seen_event_ids.add("event")

        await client.logout()

    assert client.token == ""
    assert not client.state.tasks
    assert not client.state.seen_event_ids


@pytest.mark.asyncio
async def test_rest_recovery_fetches_every_paginated_task_page():
    project_id = str(uuid.uuid4())
    task_rows = [
        _task(project_id, str(uuid.uuid4()), revision=1, status="todo")
        for _ in range(101)
    ]
    requested_pages = []

    async def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        requested_pages.append(page)
        start = (page - 1) * 100
        return httpx.Response(
            200,
            json={
                "items": task_rows[start : start + 100],
                "page": page,
                "page_size": 100,
                "total": len(task_rows),
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = RealtimeProjectClient(
            label="Test",
            project_id=project_id,
            token="test-token",
            origin="https://allowed.example",
            api_base_url="https://api.example",
            http_client=http_client,
        )
        result = await client._fetch_project_tasks()

    assert len(result) == 101
    assert requested_pages == [1, 2]
