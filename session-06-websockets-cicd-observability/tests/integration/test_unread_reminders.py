"""S5-10: unread-notification reminders against the real test DB and Redis.

Clock: every test runs at its own random, far-past "now" (years 1200-1900),
so rows other test modules leave behind (real timestamps) are never candidates.
Two tests can still land within ``max_age`` of each other, so ``worker_db``
deletes this module's far-past notifications before each test and the users a
test seeded after it (everything else cascades from the user). With that,
assertions can be exact.

The Celery tests use eager mode and are synchronous: the task drives async
code with ``asyncio.run``, which can't run inside pytest-asyncio's loop.
"""

from __future__ import annotations

import asyncio
import random
import threading
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy import delete, func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import app.worker.tasks as worker_tasks
from app.auth.roles import UserRole
from app.core.config import settings
from app.core.locks import RedisLock, lock_key
from app.models.notification import Notification
from app.models.notification_reminder import NotificationReminder
from app.models.project import Project, ProjectPriority, ProjectStatus
from app.models.task import Task, TaskPriority, TaskStatus
from app.models.user import User
from app.repositories.reminder_repository import ReminderCandidate
from app.services.reminder_service import (
    REMINDER_NOTIFICATION_TYPE,
    ReminderConfig,
    ReminderOutcome,
    RunSummary,
    _remind_one,
    run_unread_reminders,
    window_start_for,
)
from app.worker.celery_app import celery_app
from app.worker.db import run_async
from app.worker.tasks import send_unread_reminders

SessionFactory = async_sessionmaker[AsyncSession]

HOUR = timedelta(hours=1)
CONFIG = ReminderConfig(
    threshold=HOUR,
    window=timedelta(days=1),
    max_age=timedelta(days=30),
    batch_size=500,
)


# --------------------------------------------------------------------------
# Fixtures and helpers
# --------------------------------------------------------------------------


# Notifications before this instant can only come from this module's clock.
FAR_PAST_END = datetime(1901, 1, 1, tzinfo=UTC)

# Users seeded by the running test; ``worker_db`` deletes them afterwards.
_seeded_user_ids: list[uuid.UUID] = []


async def _delete_far_past_notifications(factory: SessionFactory) -> None:
    async with factory() as db:
        await db.execute(
            delete(Notification).where(Notification.created_at < FAR_PAST_END)
        )
        await db.commit()


async def _delete_users(factory: SessionFactory, user_ids: list[uuid.UUID]) -> None:
    async with factory() as db:
        await db.execute(delete(User).where(User.id.in_(user_ids)))
        await db.commit()


@pytest.fixture
def worker_db(monkeypatch: pytest.MonkeyPatch) -> Iterator[SessionFactory]:
    engine = create_async_engine(settings.test_database_url, poolclass=NullPool)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(worker_tasks, "WorkerSessionLocal", factory)
    # Leftovers from an interrupted run would otherwise count as candidates.
    run_async(_delete_far_past_notifications(factory))
    _seeded_user_ids.clear()
    yield factory
    if _seeded_user_ids:
        run_async(_delete_users(factory, _seeded_user_ids))
        _seeded_user_ids.clear()
    run_async(engine.dispose())


@pytest.fixture
def now() -> datetime:
    """A random far-past instant, 2 hours into its 1-day window."""
    base = datetime(1200, 1, 1) + timedelta(
        seconds=random.randrange(0, 700 * 365 * 86400)
    )
    return window_start_for(base, CONFIG.window) + 2 * HOUR


@pytest.fixture
def redis_client() -> Iterator[Redis]:
    c = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    try:
        c.ping()
    except (RedisError, OSError):
        pytest.skip("Redis is not running")
    yield c
    c.close()


@pytest.fixture
def lock_name(monkeypatch: pytest.MonkeyPatch, redis_client: Redis) -> Iterator[str]:
    """A per-test lock name, so a running dev beat/worker never interferes."""
    name = f"test:unread_reminders:{uuid.uuid4().hex}"
    monkeypatch.setattr(worker_tasks, "UNREAD_REMINDERS_LOCK_NAME", name)
    yield name
    redis_client.delete(lock_key(name))


@pytest.fixture(autouse=True)
def eager(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(celery_app.conf, "task_always_eager", True)
    monkeypatch.setattr(celery_app.conf, "task_eager_propagates", False)


def _sync(coro: Any) -> Any:
    return run_async(coro)


async def _make_user(db: AsyncSession, label: str) -> User:
    s = uuid.uuid4().hex[:10]
    user = User(
        name=f"{label} {s}",
        username=f"{label.lower()}_{s}",
        email=f"{label.lower()}_{s}@example.com",
        password_hash="x",
        role=UserRole.MEMBER,
    )
    db.add(user)
    await db.flush()
    return user


async def _make_task(db: AsyncSession, owner: User) -> Task:
    s = uuid.uuid4().hex[:10]
    project = Project(
        title=f"Rem {s}",
        slug=f"rem-{s}",
        priority=ProjectPriority.LOW,
        status=ProjectStatus.ACTIVE,
        owner_id=owner.id,
    )
    db.add(project)
    await db.flush()
    task = Task(
        title=f"Task {s}",
        project_id=project.id,
        priority=TaskPriority.LOW,
        status=TaskStatus.TODO,
    )
    db.add(task)
    await db.flush()
    return task


def _seed(
    factory: SessionFactory, specs: dict[str, list[dict[str, Any]]]
) -> dict[str, uuid.UUID]:
    """Create one user per key with the given notifications.

    Each notification spec: {"at": datetime, "read": bool=False, "type": str}.
    """

    async def _go() -> dict[str, uuid.UUID]:
        async with factory() as db:
            owner = await _make_user(db, "Owner")
            _seeded_user_ids.append(owner.id)
            task = await _make_task(db, owner)
            ids: dict[str, uuid.UUID] = {}
            for label, notes in specs.items():
                user = await _make_user(db, label)
                _seeded_user_ids.append(user.id)
                ids[label] = user.id
                for n in notes:
                    db.add(
                        Notification(
                            recipient_id=user.id,
                            task_id=task.id,
                            type=n.get("type", "task_assignment"),
                            message="seed",
                            is_read=n.get("read", False),
                            created_at=n["at"],
                        )
                    )
            await db.commit()
            return ids

    return _sync(_go())


def _reminders(
    factory: SessionFactory, user_ids: list[uuid.UUID]
) -> list[NotificationReminder]:
    async def _q() -> list[NotificationReminder]:
        async with factory() as db:
            rows = await db.execute(
                select(NotificationReminder)
                .where(NotificationReminder.user_id.in_(user_ids))
                .order_by(NotificationReminder.window_start)
            )
            return list(rows.scalars().all())

    return _sync(_q())


def _reminder_notifications(
    factory: SessionFactory, user_ids: list[uuid.UUID]
) -> list[Notification]:
    async def _q() -> list[Notification]:
        async with factory() as db:
            rows = await db.execute(
                select(Notification).where(
                    Notification.recipient_id.in_(user_ids),
                    Notification.type == REMINDER_NOTIFICATION_TYPE,
                )
            )
            return list(rows.scalars().all())

    return _sync(_q())


def _run(
    factory: SessionFactory, at: datetime, config: ReminderConfig = CONFIG
) -> RunSummary:
    return _sync(run_unread_reminders(factory, now=at, config=config))


# --------------------------------------------------------------------------
# Selection: the right users, threshold boundaries
# --------------------------------------------------------------------------


def test_selects_only_eligible_users(worker_db: SessionFactory, now: datetime) -> None:
    cutoff = now - CONFIG.threshold
    ids = _seed(
        worker_db,
        {
            "Eligible": [{"at": now - 3 * HOUR}, {"at": now - 2 * HOUR}],
            "AllRead": [{"at": now - 3 * HOUR, "read": True}],
            "TooRecent": [{"at": now - timedelta(minutes=30)}],
            "OnlyReminder": [
                {"at": now - 3 * HOUR, "type": REMINDER_NOTIFICATION_TYPE}
            ],
            "TooOld": [{"at": now - timedelta(days=31)}],
            "ExactlyAtCutoff": [{"at": cutoff}],
            "OneSecondOver": [{"at": cutoff - timedelta(seconds=1)}],
            "Mixed": [{"at": now - 3 * HOUR, "read": True}, {"at": now - 2 * HOUR}],
        },
    )

    summary = _run(worker_db, now)

    expected = {ids["Eligible"], ids["OneSecondOver"], ids["Mixed"]}
    assert set(summary.sent_user_ids) == expected
    assert summary.sent == 3 and summary.duplicates == 0 and summary.failed == 0

    rows = {r.user_id: r for r in _reminders(worker_db, list(ids.values()))}
    assert set(rows) == expected
    assert rows[ids["Eligible"]].unread_count == 2
    assert rows[ids["Eligible"]].oldest_unread_at == now - 3 * HOUR
    assert rows[ids["Mixed"]].unread_count == 1  # read one is not counted
    assert rows[ids["Eligible"]].window_start == window_start_for(now, CONFIG.window)


def test_reminder_notification_and_row_are_consistent(
    worker_db: SessionFactory, now: datetime
) -> None:
    ids = _seed(worker_db, {"User": [{"at": now - 5 * HOUR}, {"at": now - 4 * HOUR}]})

    _run(worker_db, now)

    [row] = _reminders(worker_db, [ids["User"]])
    [note] = _reminder_notifications(worker_db, [ids["User"]])
    assert row.notification_id == note.id
    assert note.task_id is None  # user-level, not about one task
    assert note.is_read is False
    assert note.message.startswith("You have 2 unread notifications")


@pytest.mark.parametrize(
    ("age", "eligible"),
    [
        (timedelta(minutes=59, seconds=59), False),
        (HOUR, False),  # "longer than" the threshold: equal is not enough
        (HOUR + timedelta(seconds=1), True),
        (timedelta(days=30) - timedelta(seconds=1), True),
        (timedelta(days=30), True),  # max-age bound is inclusive
        (timedelta(days=30, seconds=1), False),
    ],
)
def test_threshold_and_max_age_boundaries(
    worker_db: SessionFactory, now: datetime, age: timedelta, eligible: bool
) -> None:
    ids = _seed(worker_db, {"User": [{"at": now - age}]})

    summary = _run(worker_db, now)

    assert (ids["User"] in summary.sent_user_ids) is eligible


# --------------------------------------------------------------------------
# Idempotency: one reminder per user per window
# --------------------------------------------------------------------------


def test_second_run_in_same_window_sends_no_duplicates(
    worker_db: SessionFactory, now: datetime
) -> None:
    ids = _seed(
        worker_db, {"A": [{"at": now - 3 * HOUR}], "B": [{"at": now - 2 * HOUR}]}
    )
    users = list(ids.values())

    first = _run(worker_db, now)
    second = _run(worker_db, now)
    later_same_window = _run(worker_db, now + 20 * HOUR)  # still the same day

    assert first.sent == 2
    assert second.sent == 0 and second.candidates == 0  # pre-filtered
    assert later_same_window.sent == 0
    assert len(_reminders(worker_db, users)) == 2
    assert len(_reminder_notifications(worker_db, users)) == 2


def test_next_window_reminds_again_and_ignores_previous_reminder(
    worker_db: SessionFactory, now: datetime
) -> None:
    ids = _seed(worker_db, {"User": [{"at": now - 3 * HOUR}]})

    _run(worker_db, now)
    next_window = _run(worker_db, now + CONFIG.window)

    assert next_window.sent_user_ids == [ids["User"]]
    rows = _reminders(worker_db, [ids["User"]])
    assert len(rows) == 2
    assert rows[1].window_start == rows[0].window_start + CONFIG.window
    # The (still unread) first reminder is not itself counted as unread work
    assert rows[1].unread_count == 1


def test_stops_reminding_once_notifications_are_read(
    worker_db: SessionFactory, now: datetime
) -> None:
    ids = _seed(worker_db, {"User": [{"at": now - 3 * HOUR}]})
    _run(worker_db, now)

    async def _mark_read() -> None:
        async with worker_db() as db:
            for n in (
                await db.execute(
                    select(Notification).where(Notification.recipient_id == ids["User"])
                )
            ).scalars():
                if n.type != REMINDER_NOTIFICATION_TYPE:
                    n.is_read = True
            await db.commit()

    _sync(_mark_read())

    assert _run(worker_db, now + CONFIG.window).sent == 0


def test_claim_conflict_rolls_back_the_notification(
    worker_db: SessionFactory, now: datetime
) -> None:
    """The DB constraint, not a pre-check, decides: a second claim for the
    same window is refused and its notification is rolled back with it."""
    ids = _seed(worker_db, {"User": [{"at": now - 3 * HOUR}]})
    candidate = ReminderCandidate(ids["User"], 1, now - 3 * HOUR)
    window = window_start_for(now, CONFIG.window)

    first = _sync(_remind_one(worker_db, candidate, window_start=window, now=now))
    second = _sync(_remind_one(worker_db, candidate, window_start=window, now=now))

    assert (first, second) == (ReminderOutcome.SENT, ReminderOutcome.DUPLICATE)
    assert len(_reminders(worker_db, [ids["User"]])) == 1
    assert len(_reminder_notifications(worker_db, [ids["User"]])) == 1  # no orphan


def test_concurrent_runs_still_one_reminder_per_user(
    worker_db: SessionFactory, now: datetime
) -> None:
    """Overlap WITHOUT the lock (e.g. lock lost): the DB alone prevents spam."""
    ids = _seed(worker_db, {f"U{i}": [{"at": now - 2 * HOUR}] for i in range(6)})
    users = list(ids.values())

    async def _race() -> list[RunSummary]:
        return list(
            await asyncio.gather(
                *(
                    run_unread_reminders(worker_db, now=now, config=CONFIG)
                    for _ in range(4)
                )
            )
        )

    summaries = _sync(_race())

    assert sum(s.sent for s in summaries) == 6
    assert len(_reminders(worker_db, users)) == 6
    assert len(_reminder_notifications(worker_db, users)) == 6  # no orphans


def test_unique_constraint_on_user_and_window(
    worker_db: SessionFactory, now: datetime
) -> None:
    from sqlalchemy.exc import IntegrityError

    ids = _seed(worker_db, {"User": [{"at": now - 3 * HOUR}]})
    _run(worker_db, now)
    [row] = _reminders(worker_db, [ids["User"]])

    async def _second_row() -> None:
        async with worker_db() as db:
            note = Notification(
                recipient_id=ids["User"], type="x", message="x", created_at=now
            )
            db.add(note)
            await db.flush()
            db.add(
                NotificationReminder(
                    user_id=ids["User"],
                    window_start=row.window_start,
                    notification_id=note.id,
                    unread_count=1,
                    oldest_unread_at=now,
                )
            )
            await db.flush()

    with pytest.raises(IntegrityError, match="uq_notification_reminder_user_window"):
        _sync(_second_row())


# --------------------------------------------------------------------------
# Scale and failure handling
# --------------------------------------------------------------------------


def test_keyset_batches_cover_every_user(
    worker_db: SessionFactory, now: datetime
) -> None:
    ids = _seed(worker_db, {f"U{i}": [{"at": now - 2 * HOUR}] for i in range(5)})
    small = ReminderConfig(
        threshold=CONFIG.threshold,
        window=CONFIG.window,
        max_age=CONFIG.max_age,
        batch_size=2,
    )

    summary = _run(worker_db, now, small)

    assert set(summary.sent_user_ids) == set(ids.values())
    assert summary.batches == 3


def test_user_deleted_after_scan_is_skipped_not_fatal(
    worker_db: SessionFactory, now: datetime
) -> None:
    ghost = ReminderCandidate(uuid.uuid4(), 1, now - 3 * HOUR)
    outcome = _sync(
        _remind_one(
            worker_db, ghost, window_start=window_start_for(now, CONFIG.window), now=now
        )
    )
    assert outcome is ReminderOutcome.FAILED


def test_window_start_is_epoch_aligned() -> None:
    day = timedelta(days=1)

    def utc(
        year: int, month: int, day_: int, hour: int = 0, minute: int = 0, sec: int = 0
    ) -> datetime:
        return datetime(year, month, day_, hour, minute, sec, tzinfo=UTC)

    # Naive input is taken to be UTC; the result is always aware UTC.
    assert window_start_for(datetime(2026, 11, 30, 15, 42), day) == utc(2026, 11, 30)
    assert window_start_for(utc(2026, 11, 30), day) == utc(2026, 11, 30)
    ten = timedelta(minutes=10)
    assert window_start_for(utc(2026, 11, 30, 15, 49, 59), ten) == utc(
        2026, 11, 30, 15, 40
    )
    assert window_start_for(utc(1500, 6, 1, 3), day) == utc(1500, 6, 1)
    # 02:00 at UTC+5 is 21:00 UTC the previous day: the UTC window is used.
    karachi = timezone(timedelta(hours=5))
    assert window_start_for(datetime(2026, 12, 1, 2, tzinfo=karachi), day) == utc(
        2026, 11, 30
    )


# --------------------------------------------------------------------------
# The Celery task: lock, overlap, Redis failures (eager mode)
# --------------------------------------------------------------------------


@pytest.fixture
def fake_run(monkeypatch: pytest.MonkeyPatch) -> list[datetime]:
    """Replace the DB work with a recorder (task-level tests only)."""
    calls: list[datetime] = []

    async def _fake(
        _factory: Any, *, now: datetime, config: ReminderConfig
    ) -> RunSummary:
        calls.append(now)
        return RunSummary(window_start=now, cutoff=now - config.threshold)

    monkeypatch.setattr(worker_tasks, "run_unread_reminders", _fake)
    return calls


def test_task_runs_and_releases_lock(
    lock_name: str, redis_client: Redis, fake_run: list
) -> None:
    result = send_unread_reminders.delay()

    assert result.state == "SUCCESS"
    assert result.result["status"] == "completed"
    assert len(fake_run) == 1
    assert redis_client.exists(lock_key(lock_name)) == 0


def test_task_skips_when_lock_is_held(
    lock_name: str,
    redis_client: Redis,
    fake_run: list,
    caplog: pytest.LogCaptureFixture,
) -> None:
    holder = RedisLock(redis_client, lock_name, ttl_seconds=60)
    assert holder.acquire()

    with caplog.at_level("INFO"):
        result = send_unread_reminders.delay()

    assert result.result["status"] == "skipped"
    assert result.result["reason"] == "lock_held"
    assert fake_run == []
    assert "reason=lock_held" in caplog.text
    assert redis_client.get(lock_key(lock_name)) == holder.token  # not stolen/released


def test_overlapping_task_runs_only_one_works(
    lock_name: str, redis_client: Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real overlap: run 1 is mid-work in another thread when run 2 starts."""
    started, finish = threading.Event(), threading.Event()

    async def _slow(
        _factory: Any,
        *,
        now: datetime,
        config: ReminderConfig,  # noqa: ARG001 - mirrors the real signature
    ) -> RunSummary:
        started.set()
        await asyncio.to_thread(finish.wait, 10)
        return RunSummary(window_start=now, cutoff=now)

    monkeypatch.setattr(worker_tasks, "run_unread_reminders", _slow)
    results: dict[str, Any] = {}
    first = threading.Thread(
        target=lambda: results.setdefault("first", send_unread_reminders.delay().result)
    )
    first.start()
    assert started.wait(10)

    results["second"] = send_unread_reminders.delay().result
    finish.set()
    first.join(10)

    assert results["second"]["status"] == "skipped"
    assert results["second"]["reason"] == "lock_held"
    assert results["first"]["status"] == "completed"
    assert redis_client.exists(lock_key(lock_name)) == 0


def test_lock_released_even_when_the_run_fails(
    lock_name: str, redis_client: Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _boom(*_a: Any, **_k: Any) -> RunSummary:
        raise OperationalError("SELECT", {}, ConnectionResetError("db down"))

    monkeypatch.setattr(worker_tasks, "run_unread_reminders", _boom)

    result = send_unread_reminders.delay()

    assert result.state == "FAILURE"
    assert redis_client.exists(lock_key(lock_name)) == 0  # next run is not blocked


def test_expired_lock_lets_the_next_run_proceed(
    lock_name: str, redis_client: Redis, fake_run: list
) -> None:
    crashed = RedisLock(redis_client, lock_name, ttl_seconds=1)
    crashed.acquire()  # a run that died without releasing
    assert send_unread_reminders.delay().result["reason"] == "lock_held"

    import time

    time.sleep(1.2)

    assert send_unread_reminders.delay().result["status"] == "completed"
    assert len(fake_run) == 1


def test_task_skips_when_redis_is_down(
    monkeypatch: pytest.MonkeyPatch, fake_run: list, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(
        worker_tasks,
        "lock_redis_client",
        lambda: Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.2),
    )

    with caplog.at_level("ERROR"):
        result = send_unread_reminders.delay()

    assert result.state == "SUCCESS"
    assert result.result == {
        "status": "skipped",
        "reason": "lock_unavailable",
        "run_id": result.result["run_id"],
    }
    assert fake_run == []  # fail closed: no work without the lock
    assert "reason=lock_unavailable" in caplog.text


@pytest.mark.usefixtures("lock_name")
def test_task_end_to_end_with_real_db(
    worker_db: SessionFactory,
    now: datetime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = _seed(worker_db, {"User": [{"at": now - 3 * HOUR}]})
    monkeypatch.setattr(worker_tasks, "_utcnow", lambda: now)
    monkeypatch.setattr(settings, "UNREAD_REMINDER_THRESHOLD_SECONDS", 3600)
    monkeypatch.setattr(settings, "UNREAD_REMINDER_WINDOW_SECONDS", 86400)

    first = send_unread_reminders.delay().result
    second = send_unread_reminders.delay().result

    assert first["status"] == "completed" and first["sent"] == 1
    assert second["status"] == "completed" and second["sent"] == 0
    assert "sent_user_ids" not in first  # result stays small
    assert len(_reminders(worker_db, [ids["User"]])) == 1


def test_deleting_a_user_removes_their_reminders(
    worker_db: SessionFactory, now: datetime
) -> None:
    ids = _seed(worker_db, {"User": [{"at": now - 3 * HOUR}]})
    _run(worker_db, now)

    async def _delete_user() -> int:
        async with worker_db() as db:
            await db.execute(delete(User).where(User.id == ids["User"]))
            await db.commit()
            count = await db.execute(
                select(func.count(NotificationReminder.id)).where(
                    NotificationReminder.user_id == ids["User"]
                )
            )
            return int(count.scalar_one())

    assert _sync(_delete_user()) == 0
