"""Dead-letter list: failed jobs are stored, listed and replayed, never lost.

Runs against the real Redis from settings (skipped if it isn't running). Each
test uses its own key, so a developer's real dead-letter list is untouched.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from redis import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import RedisError

from app.core.config import settings
from app.worker import dead_letter as dlq
from app.worker.dead_letter import DeadLetter


@pytest.fixture
def client() -> Iterator[Redis]:
    c = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    try:
        c.ping()
    except (RedisError, OSError):
        pytest.skip("Redis is not running")
    yield c
    c.close()


@pytest.fixture
def key(client: Redis, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    test_key = f"test:dlq:{uuid.uuid4().hex}"
    monkeypatch.setattr(dlq, "DEAD_LETTER_KEY", test_key)
    yield test_key
    client.delete(test_key)


def _entry(n: int = 1, reason: str = "retries_exhausted") -> DeadLetter:
    return DeadLetter(
        task_id=f"task-{n}",
        task_name="taskflow.send_assignment_notification",
        task_args=[str(uuid.UUID(int=n))],
        reason=reason,
        error="TransientNotificationError('attempt 6')",
        attempts=6,
        failed_at=datetime.now(UTC),
    )


class _RecordingCelery:
    def __init__(self, fail: bool = False) -> None:
        self.sent: list[tuple[str, Any, Any]] = []
        self._fail = fail

    def send_task(self, name: str, args: Any = None, kwargs: Any = None) -> None:
        if self._fail:
            raise RedisConnectionError("broker down")
        self.sent.append((name, args, kwargs))


@pytest.mark.usefixtures("key")
def test_record_and_list_newest_first(client: Redis) -> None:
    assert dlq.record_dead_letter(_entry(1)) is True
    assert dlq.record_dead_letter(_entry(2, reason="permanent")) is True

    entries = dlq.list_dead_letters(client)

    assert [e.task_id for e in entries] == ["task-2", "task-1"]
    assert entries[0].reason == "permanent"
    assert entries[1].task_args == [str(uuid.UUID(int=1))]


def test_list_is_capped(
    client: Redis, key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dlq, "DEAD_LETTER_MAX_ENTRIES", 3)
    for n in range(5):
        dlq.record_dead_letter(_entry(n))

    assert client.llen(key) == 3
    assert [e.task_id for e in dlq.list_dead_letters(client)] == [
        "task-4",
        "task-3",
        "task-2",
    ]


@pytest.mark.usefixtures("key")
def test_replay_requeues_oldest_first_and_removes_them(client: Redis) -> None:
    for n in range(3):
        dlq.record_dead_letter(_entry(n))
    app = _RecordingCelery()

    replayed = dlq.replay_dead_letters(client, app, count=2)  # type: ignore[arg-type]

    assert replayed == 2
    assert [args for _, args, _ in app.sent] == [
        [str(uuid.UUID(int=0))],
        [str(uuid.UUID(int=1))],
    ]
    assert [e.task_id for e in dlq.list_dead_letters(client)] == ["task-2"]


def test_replay_keeps_the_entry_when_the_broker_is_down(
    client: Redis, key: str
) -> None:
    dlq.record_dead_letter(_entry(1))

    with pytest.raises(RedisConnectionError):
        dlq.replay_dead_letters(client, _RecordingCelery(fail=True), count=1)  # type: ignore[arg-type]

    assert client.llen(key) == 1


def test_unreadable_entries_are_skipped(client: Redis, key: str) -> None:
    client.lpush(key, "not json")
    dlq.record_dead_letter(_entry(1))

    assert [e.task_id for e in dlq.list_dead_letters(client)] == ["task-1"]
    assert dlq.replay_dead_letters(client, _RecordingCelery(), count=5) == 1  # type: ignore[arg-type]
    assert client.llen(key) == 0


def test_recording_never_raises_when_redis_is_down(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    unreachable = Redis.from_url(
        "redis://127.0.0.1:1/0", socket_connect_timeout=0.2, socket_timeout=0.2
    )
    monkeypatch.setattr(dlq, "dead_letter_redis_client", lambda: unreachable)

    with caplog.at_level("ERROR"):
        assert dlq.record_dead_letter(_entry(1)) is False

    messages = [r.getMessage() for r in caplog.records]
    # the failure is still in the logs even though it could not be stored
    assert any("dead letter: task=" in m and "task-1" in m for m in messages)
    assert any("NOT stored" in m for m in messages)
