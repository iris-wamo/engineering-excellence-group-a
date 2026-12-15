"""S5-09 demo: assignment notifications as a retrying Celery job.

Drives a running API and reads the database and broker queue to show what the
worker did. Run the steps from ``docs/s5-09-assignment-notification.md``.

Modes (``MODE`` env var):
    assign     Seed a project, assign COUNT tasks over HTTP, print per-request
               latency and queue depth. WAIT=1 also waits for the worker to
               write the notifications. DELETE_LAST=1 deletes the last task
               right after assigning it (its job then fails permanently).
    wait       Wait for the notifications of the last ``assign`` run.
    redeliver  Send every job of the last run again (duplicate delivery).
    queue      Print how many messages wait in the broker queue.

Examples:
    MODE=assign COUNT=3 WAIT=1 uv run python -m scripts.demo_assignment_notification
    MODE=wait uv run python -m scripts.demo_assignment_notification
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
import uuid
from pathlib import Path

import httpx
import redis
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.auth.passwords import hash_password
from app.auth.roles import UserRole
from app.auth.tokens import create_access_token
from app.core.config import settings
from app.models.notification import Notification
from app.models.project import Project, ProjectPriority, ProjectStatus
from app.models.project_member import ProjectMember
from app.models.task import Task, TaskPriority, TaskStatus
from app.models.user import User

BASE_URL = os.environ.get("BASE_URL", "http://localhost:8000")
MODE = os.environ.get("MODE", "assign")
COUNT = int(os.environ.get("COUNT", "3"))
WAIT = os.environ.get("WAIT", "0") == "1"
DELETE_LAST = os.environ.get("DELETE_LAST", "0") == "1"
TIMEOUT = float(os.environ.get("TIMEOUT", "90"))
STATE = Path(
    os.environ.get(
        "STATE", Path(tempfile.gettempdir()) / "taskflow_s5_09_demo_state.json"
    )
)
QUEUE = "celery"


def _factory():
    engine = create_async_engine(settings.DATABASE_URL, poolclass=NullPool)
    return engine, sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False
    )


def _ts() -> str:
    return time.strftime("%H:%M:%S")


def queue_depth() -> int | str:
    """Messages waiting in the broker queue ("unavailable" if Redis is down)."""
    client = redis.Redis.from_url(settings.CELERY_BROKER_URL, socket_timeout=1)
    try:
        return int(client.llen(QUEUE))  # type: ignore[arg-type]
    except redis.RedisError:
        return "unavailable (broker down)"
    finally:
        client.close()


async def _seed(count: int) -> dict:
    engine, factory = _factory()
    s = uuid.uuid4().hex[:6]
    pw = hash_password("DemoPassword123!")
    async with factory() as db:
        admin = User(
            name=f"Demo Lead {s}",
            username=f"demo_lead_{s}",
            email=f"demo_lead_{s}@example.com",
            password_hash=pw,
            role=UserRole.ADMIN,
        )
        dev = User(
            name=f"Demo Dev {s}",
            username=f"demo_dev_{s}",
            email=f"demo_dev_{s}@example.com",
            password_hash=pw,
            role=UserRole.MEMBER,
        )
        db.add_all([admin, dev])
        await db.flush()
        project = Project(
            title=f"S5-09 Demo {s}",
            slug=f"s5-09-demo-{s}",
            priority=ProjectPriority.MEDIUM,
            status=ProjectStatus.ACTIVE,
            owner_id=admin.id,
        )
        db.add(project)
        await db.flush()
        db.add(
            ProjectMember(project_id=project.id, user_id=dev.id, member_role="member")
        )
        tasks = [
            Task(
                title=f"Demo task {i + 1} ({s})",
                project_id=project.id,
                priority=TaskPriority.MEDIUM,
                status=TaskStatus.TODO,
            )
            for i in range(count)
        ]
        db.add_all(tasks)
        await db.commit()
        out = {
            "admin_id": str(admin.id),
            "dev_id": str(dev.id),
            "task_ids": [str(t.id) for t in tasks],
        }
    await engine.dispose()
    return out


async def _delete_task(task_id: str) -> None:
    engine, factory = _factory()
    async with factory() as db:
        await db.execute(delete(Task).where(Task.id == uuid.UUID(task_id)))
        await db.commit()
    await engine.dispose()


async def _notifications(history_ids: list[str]) -> dict[str, Notification]:
    engine, factory = _factory()
    async with factory() as db:
        rows = await db.execute(
            select(Notification).where(
                Notification.assignment_history_id.in_(
                    [uuid.UUID(h) for h in history_ids]
                )
            )
        )
        found = {str(n.assignment_history_id): n for n in rows.scalars().all()}
    await engine.dispose()
    return found


def assign() -> None:
    seed = asyncio.run(_seed(COUNT))
    token = create_access_token(uuid.UUID(seed["admin_id"]), UserRole.ADMIN).token
    print(f"[{_ts()}] queue depth before: {queue_depth()}")
    runs = []
    with httpx.Client(headers={"Authorization": f"Bearer {token}"}, timeout=30) as c:
        for task_id in seed["task_ids"]:
            start = time.perf_counter()
            r = c.post(
                f"{BASE_URL}/tasks/{task_id}/assign",
                json={"assignee_id": seed["dev_id"]},
            )
            ms = (time.perf_counter() - start) * 1000
            r.raise_for_status()
            body = r.json()
            hid = body["assignment_history"]["id"]
            runs.append({"task_id": task_id, "history_id": hid})
            print(
                f"[{_ts()}] POST /tasks/{task_id[:8]}…/assign -> {r.status_code} "
                f"in {ms:6.1f} ms  notification_queued={body['notification_queued']}  "
                f"'notification' in body={'notification' in body}  history={hid[:8]}…"
            )
    if DELETE_LAST and runs:
        asyncio.run(_delete_task(runs[-1]["task_id"]))
        print(
            f"[{_ts()}] deleted task {runs[-1]['task_id'][:8]}… (its job must fail permanently)"
        )
        runs[-1]["deleted"] = True
    print(f"[{_ts()}] queue depth after: {queue_depth()}")
    STATE.write_text(json.dumps({"runs": runs}, indent=2))
    if WAIT:
        wait()


def wait() -> None:
    runs = json.loads(STATE.read_text())["runs"]
    expected = [r["history_id"] for r in runs if not r.get("deleted")]
    start = time.perf_counter()
    seen: set[str] = set()
    while True:
        found = asyncio.run(_notifications(expected))
        for hid, n in found.items():
            if hid not in seen:
                seen.add(hid)
                print(
                    f"[{_ts()}] +{time.perf_counter() - start:5.1f}s notification for "
                    f"history {hid[:8]}…: {n.message!r}"
                )
        if len(seen) == len(expected):
            break
        if time.perf_counter() - start > TIMEOUT:
            print(f"[{_ts()}] timed out: {len(seen)}/{len(expected)} notifications")
            break
        time.sleep(0.5)
    print(
        f"[{_ts()}] {len(seen)}/{len(expected)} notifications written; queue depth {queue_depth()}"
    )
    deleted = [r for r in runs if r.get("deleted")]
    if deleted:
        gone = asyncio.run(_notifications([r["history_id"] for r in deleted]))
        print(f"[{_ts()}] notifications for deleted tasks: {len(gone)} (expected 0)")


def redeliver() -> None:
    from app.worker.tasks import send_assignment_notification

    runs = json.loads(STATE.read_text())["runs"]
    ids = [r["history_id"] for r in runs if not r.get("deleted")]
    before = asyncio.run(_notifications(ids))
    for hid in ids:
        res = send_assignment_notification.delay(hid)
        print(f"[{_ts()}] re-sent job for history {hid[:8]}… -> {res.get(timeout=30)}")
    after = asyncio.run(_notifications(ids))
    print(
        f"[{_ts()}] notification rows before={len(before)} after={len(after)} (must be equal)"
    )


if __name__ == "__main__":
    {
        "assign": assign,
        "wait": wait,
        "redeliver": redeliver,
        "queue": lambda: print(queue_depth()),
    }[MODE]()
