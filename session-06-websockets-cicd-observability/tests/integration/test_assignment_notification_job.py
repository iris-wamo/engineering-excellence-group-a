"""S5-09: the assignment notification Celery job, run in eager mode.

Eager mode runs ``.delay()`` inline, including Celery's autoretry: a retried
attempt is re-applied immediately (the backoff countdown is skipped), so the
retry path is fast and deterministic. The job talks to the real test database.

These tests are synchronous on purpose. The task drives async code with
``asyncio.run`` (a new event loop per call), which cannot run inside a pytest
asyncio test's already-running loop.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import app.worker.dead_letter as dead_letter_module
import app.worker.tasks as worker_tasks
from app.auth.roles import UserRole
from app.core.config import settings
from app.models.notification import Notification
from app.models.project import Project, ProjectPriority, ProjectStatus
from app.models.task import Task, TaskPriority, TaskStatus
from app.models.task_assignment_history import TaskAssignmentHistory
from app.models.user import User
from app.repositories.notification_repository import NotificationRepository
from app.services.notification_service import (
    DeliveryOutcome,
    PermanentNotificationError,
    TransientNotificationError,
    deliver_assignment_notification,
)
from app.worker.celery_app import celery_app
from app.worker.db import run_async
from app.worker.dead_letter import DeadLetter
from app.worker.tasks import send_assignment_notification

SessionFactory = async_sessionmaker[AsyncSession]


@pytest.fixture
def worker_db(monkeypatch: pytest.MonkeyPatch) -> Iterator[SessionFactory]:
    """Point the worker's session factory at the test DB (NullPool, like prod)."""
    engine = create_async_engine(settings.test_database_url, poolclass=NullPool)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(worker_tasks, "WorkerSessionLocal", factory)
    yield factory
    run_async(engine.dispose())


@pytest.fixture(autouse=True)
def dead_letters(monkeypatch: pytest.MonkeyPatch) -> list[DeadLetter]:
    """Capture dead letters instead of writing to the real Redis list."""
    recorded: list[DeadLetter] = []

    def _record(entry: DeadLetter) -> bool:
        recorded.append(entry)
        return True

    monkeypatch.setattr(dead_letter_module, "record_dead_letter", _record)
    return recorded


@pytest.fixture(autouse=True)
def eager(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run tasks inline; failures land on the result instead of raising."""
    monkeypatch.setattr(celery_app.conf, "task_always_eager", True)
    monkeypatch.setattr(celery_app.conf, "task_eager_propagates", False)
    monkeypatch.setattr(settings, "NOTIFICATION_FAIL_FIRST_N", 0)


@pytest.fixture
def delivery_calls(monkeypatch: pytest.MonkeyPatch) -> list[uuid.UUID]:
    """Count how often the job reaches the delivery step (real delivery still runs)."""
    calls: list[uuid.UUID] = []
    real = worker_tasks.deliver_assignment_notification

    async def _spy(factory: Any, history_id: uuid.UUID) -> Any:
        calls.append(history_id)
        return await real(factory, history_id)

    monkeypatch.setattr(worker_tasks, "deliver_assignment_notification", _spy)
    return calls


async def _seed(factory: SessionFactory) -> dict[str, uuid.UUID]:
    """An assigner, an assignee, a project, a task and one assignment row."""
    s = uuid.uuid4().hex[:10]
    async with factory() as db:
        assigner = User(
            name=f"Lead {s}",
            username=f"lead_{s}",
            email=f"lead_{s}@example.com",
            password_hash="x",
            role=UserRole.MANAGER,
        )
        assignee = User(
            name=f"Dev {s}",
            username=f"dev_{s}",
            email=f"dev_{s}@example.com",
            password_hash="x",
            role=UserRole.MEMBER,
        )
        db.add_all([assigner, assignee])
        await db.flush()
        project = Project(
            title=f"Notif {s}",
            slug=f"notif-{s}",
            priority=ProjectPriority.MEDIUM,
            status=ProjectStatus.ACTIVE,
            owner_id=assigner.id,
        )
        db.add(project)
        await db.flush()
        task = Task(
            title=f"Ship S5-09 {s}",
            project_id=project.id,
            assigned_to=assignee.id,
            priority=TaskPriority.HIGH,
            status=TaskStatus.TODO,
        )
        db.add(task)
        await db.flush()
        history = TaskAssignmentHistory(
            task_id=task.id,
            new_assignee_id=assignee.id,
            assigned_by_id=assigner.id,
        )
        db.add(history)
        await db.commit()
        return {
            "history_id": history.id,
            "task_id": task.id,
            "assignee_id": assignee.id,
            "assigner_id": assigner.id,
        }


def _seed_sync(factory: SessionFactory) -> dict[str, uuid.UUID]:
    return run_async(_seed(factory))


def _notifications(factory: SessionFactory, task_id: uuid.UUID) -> list[Notification]:
    async def _q() -> list[Notification]:
        async with factory() as db:
            rows = await db.execute(
                select(Notification).where(Notification.task_id == task_id)
            )
            return list(rows.scalars().all())

    return run_async(_q())


def _delete(factory: SessionFactory, model: Any, row_id: uuid.UUID) -> None:
    async def _d() -> None:
        async with factory() as db:
            await db.execute(delete(model).where(model.id == row_id))
            await db.commit()

    run_async(_d())


# --------------------------------------------------------------------------
# Retry policy
# --------------------------------------------------------------------------


def test_task_retry_policy_is_configured() -> None:
    task = send_assignment_notification
    assert task.name == "taskflow.send_assignment_notification"
    assert task.max_retries == 5
    assert task.retry_backoff is True
    assert task.retry_jitter is True
    retried = tuple(task.autoretry_for)
    assert TransientNotificationError in retried
    assert OperationalError in retried
    # Permanent problems must never be in the retry list
    assert not any(issubclass(IntegrityError, t) for t in retried)
    assert PermanentNotificationError not in retried


# --------------------------------------------------------------------------
# Acceptance: success, retry-then-success, permanent failure, duplicate
# --------------------------------------------------------------------------


def test_success_creates_one_notification(
    worker_db: SessionFactory, delivery_calls: list, dead_letters: list[DeadLetter]
) -> None:
    ids = _seed_sync(worker_db)

    result = send_assignment_notification.delay(str(ids["history_id"]))

    assert result.state == "SUCCESS"
    assert result.result["status"] == "created"
    assert result.result["attempts"] == 1
    assert len(delivery_calls) == 1
    [row] = _notifications(worker_db, ids["task_id"])
    assert row.recipient_id == ids["assignee_id"]
    assert row.assignment_history_id == ids["history_id"]
    assert row.type == "task_assignment"
    assert row.is_read is False
    assert "Ship S5-09" in row.message and "Lead" in row.message
    assert result.result["notification_id"] == str(row.id)
    assert dead_letters == []


def test_retry_then_success_with_fail_first_n_flag(
    worker_db: SessionFactory,
    delivery_calls: list,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "NOTIFICATION_FAIL_FIRST_N", 2)
    ids = _seed_sync(worker_db)

    result = send_assignment_notification.delay(str(ids["history_id"]))

    # attempts 1 and 2 fail transiently, attempt 3 delivers
    assert result.state == "SUCCESS"
    assert result.result["status"] == "created"
    assert result.result["attempts"] == 3
    assert len(delivery_calls) == 1
    assert len(_notifications(worker_db, ids["task_id"])) == 1


def test_retries_a_real_transient_db_error(
    worker_db: SessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dropped DB connection (OperationalError) is retried, then succeeds."""
    ids = _seed_sync(worker_db)
    real = worker_tasks.deliver_assignment_notification
    calls = {"n": 0}

    async def _flaky(factory: Any, history_id: uuid.UUID) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise OperationalError("SELECT 1", {}, ConnectionResetError("db gone"))
        return await real(factory, history_id)

    monkeypatch.setattr(worker_tasks, "deliver_assignment_notification", _flaky)

    result = send_assignment_notification.delay(str(ids["history_id"]))

    assert result.state == "SUCCESS"
    assert result.result["attempts"] == 2
    assert calls["n"] == 2
    assert len(_notifications(worker_db, ids["task_id"])) == 1


def test_gives_up_after_max_retries(
    worker_db: SessionFactory,
    delivery_calls: list,
    monkeypatch: pytest.MonkeyPatch,
    dead_letters: list[DeadLetter],
) -> None:
    """1 attempt + 5 retries, then FAILURE and a dead letter; nothing is written."""
    monkeypatch.setattr(settings, "NOTIFICATION_FAIL_FIRST_N", 100)
    ids = _seed_sync(worker_db)

    result = send_assignment_notification.delay(str(ids["history_id"]))

    assert result.state == "FAILURE"
    assert isinstance(result.result, TransientNotificationError)
    assert "attempt 6" in str(result.result)
    assert delivery_calls == []
    assert _notifications(worker_db, ids["task_id"]) == []
    [letter] = dead_letters
    assert letter.reason == "retries_exhausted"
    assert letter.task_name == "taskflow.send_assignment_notification"
    assert letter.task_args == [str(ids["history_id"])]
    assert letter.attempts == 6
    assert "TransientNotificationError" in letter.error


def test_no_retry_when_task_deleted(
    worker_db: SessionFactory, delivery_calls: list, dead_letters: list[DeadLetter]
) -> None:
    ids = _seed_sync(worker_db)
    _delete(worker_db, Task, ids["task_id"])  # cascades to the history row

    result = send_assignment_notification.delay(str(ids["history_id"]))

    assert result.state == "SUCCESS"  # finished, not failed, not retried
    assert result.result["status"] == "skipped"
    assert "not found" in result.result["reason"]
    assert result.result["attempts"] == 1
    assert len(delivery_calls) == 1
    [letter] = dead_letters
    assert letter.reason == "permanent"
    assert letter.task_args == [str(ids["history_id"])]


def test_no_retry_when_assignee_deleted(
    worker_db: SessionFactory, delivery_calls: list
) -> None:
    ids = _seed_sync(worker_db)
    _delete(worker_db, User, ids["assignee_id"])

    result = send_assignment_notification.delay(str(ids["history_id"]))

    assert result.state == "SUCCESS"
    assert result.result["status"] == "skipped"
    assert result.result["attempts"] == 1
    assert len(delivery_calls) == 1
    assert _notifications(worker_db, ids["task_id"]) == []


def test_no_retry_on_invalid_arguments(
    delivery_calls: list, dead_letters: list[DeadLetter]
) -> None:
    result = send_assignment_notification.delay("not-a-uuid")

    assert result.state == "SUCCESS"
    assert result.result["status"] == "skipped"
    assert result.result["reason"] == "invalid"
    assert result.result["attempts"] == 1
    assert delivery_calls == []
    [letter] = dead_letters
    assert letter.reason == "permanent"
    assert letter.task_args == ["not-a-uuid"]


@pytest.mark.usefixtures("worker_db")
def test_permanent_failure_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    missing = uuid.uuid4()
    with caplog.at_level("ERROR"):
        send_assignment_notification.delay(str(missing))
    assert any(
        "permanent failure, not retrying" in r.getMessage()
        and str(missing) in r.getMessage()
        for r in caplog.records
    )


def test_duplicate_delivery_creates_no_second_notification(
    worker_db: SessionFactory, delivery_calls: list
) -> None:
    """At-least-once delivery: the same message processed twice."""
    ids = _seed_sync(worker_db)

    first = send_assignment_notification.delay(str(ids["history_id"]))
    second = send_assignment_notification.delay(str(ids["history_id"]))

    assert first.result["status"] == "created"
    assert second.result["status"] == "duplicate"
    assert second.state == "SUCCESS"
    assert len(delivery_calls) == 2
    assert len(_notifications(worker_db, ids["task_id"])) == 1


# --------------------------------------------------------------------------
# Idempotency under concurrency, and the DB constraint itself
# --------------------------------------------------------------------------


def test_concurrent_duplicate_deliveries_write_one_row(
    worker_db: SessionFactory,
) -> None:
    """Two workers racing on the same message: the unique constraint decides."""
    import asyncio

    ids = _seed_sync(worker_db)

    async def _race() -> list[DeliveryOutcome]:
        results = await asyncio.gather(
            *(
                deliver_assignment_notification(worker_db, ids["history_id"])
                for _ in range(5)
            )
        )
        return [r.outcome for r in results]

    outcomes = run_async(_race())

    assert sorted(outcomes) == sorted(
        [DeliveryOutcome.CREATED] + [DeliveryOutcome.DUPLICATE] * 4
    )
    assert len(_notifications(worker_db, ids["task_id"])) == 1


def test_unique_constraint_rejects_second_row_for_same_assignment(
    worker_db: SessionFactory,
) -> None:
    ids = _seed_sync(worker_db)

    async def _insert_twice() -> None:
        async with worker_db() as db:
            for _ in range(2):
                db.add(
                    Notification(
                        recipient_id=ids["assignee_id"],
                        task_id=ids["task_id"],
                        assignment_history_id=ids["history_id"],
                        type="task_assignment",
                        message="dup",
                    )
                )
                await db.flush()

    with pytest.raises(IntegrityError, match="uq_notification_assignment_history_id"):
        run_async(_insert_twice())


def test_fk_race_during_insert_is_permanent(
    worker_db: SessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row deleted between lookup and insert (FK violation) is not retried."""
    ids = _seed_sync(worker_db)

    async def _fk_violation(*_a: Any, **_k: Any) -> None:
        raise IntegrityError("INSERT", {}, Exception("violates foreign key"))

    monkeypatch.setattr(
        NotificationRepository, "insert_for_assignment_if_absent", _fk_violation
    )

    result = send_assignment_notification.delay(str(ids["history_id"]))

    assert result.state == "SUCCESS"
    assert result.result["status"] == "skipped"
    assert result.result["attempts"] == 1


def test_notifications_without_assignment_link_do_not_collide(
    worker_db: SessionFactory,
) -> None:
    """Legacy/other notifications have NULL history id; NULLs are distinct."""
    ids = _seed_sync(worker_db)

    async def _insert() -> int:
        async with worker_db() as db:
            for _ in range(2):
                db.add(
                    Notification(
                        recipient_id=ids["assignee_id"],
                        task_id=ids["task_id"],
                        type="other",
                        message="no link",
                    )
                )
            await db.commit()
            count = await db.execute(
                select(func.count(Notification.id)).where(
                    Notification.task_id == ids["task_id"]
                )
            )
            return int(count.scalar_one())

    assert run_async(_insert()) == 2
