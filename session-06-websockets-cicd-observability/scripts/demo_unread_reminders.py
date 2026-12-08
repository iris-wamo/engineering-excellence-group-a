"""S5-10 demo: periodic unread-notification reminders with an overlap lock.

Modes (``MODE`` env var, or ``make demo-reminders STEP=...``):
    seed       Create demo users: ELIGIBLE users with notifications already
               unread for longer than the threshold, plus one user whose
               notifications are read and one whose are too recent.
    status     Per seeded user: unread count, reminders sent (by window) and
               the lock key's current holder/TTL.
    hold-lock  Hold taskflow:lock:unread_reminders for HOLD seconds, like a
               long-running job (Beat ticks meanwhile must skip).
    trigger    Enqueue COUNT runs at once (overlap) and print each result.
    explain    EXPLAIN ANALYZE the candidate query (index usage).
    bulk       Insert BULK extra unread notifications for one user, to make
               EXPLAIN meaningful.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from redis import Redis
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.auth.roles import UserRole
from app.core.config import settings
from app.core.locks import RedisLock, lock_key
from app.models.notification import Notification
from app.models.notification_reminder import NotificationReminder
from app.models.user import User
from app.services.reminder_service import REMINDER_NOTIFICATION_TYPE, window_start_for

MODE = os.environ.get("MODE", "status")
ELIGIBLE = int(os.environ.get("ELIGIBLE", "3"))
HOLD = int(os.environ.get("HOLD", "75"))
COUNT = int(os.environ.get("COUNT", "3"))
BULK = int(os.environ.get("BULK", "50000"))
LOCK_NAME = "unread_reminders"
STATE = Path(tempfile.gettempdir()) / "taskflow_s5_10_demo_state.json"


def _ts() -> str:
    return time.strftime("%H:%M:%S")


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _factory():
    engine = create_async_engine(settings.DATABASE_URL, poolclass=NullPool)
    return engine, sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False
    )


def _redis() -> Redis:
    return Redis.from_url(settings.REDIS_URL, decode_responses=True)


async def _seed() -> None:
    engine, factory = _factory()
    now = _utcnow()
    old = now - timedelta(seconds=settings.UNREAD_REMINDER_THRESHOLD_SECONDS + 60)
    s = uuid.uuid4().hex[:6]
    users: dict[str, str] = {}
    async with factory() as db:

        def user(label: str) -> User:
            u = User(
                name=f"Reminder {label} {s}",
                username=f"rem_{label.lower()}_{s}",
                email=f"rem_{label.lower()}_{s}@example.com",
                password_hash="x",
                role=UserRole.MEMBER,
            )
            db.add(u)
            return u

        plan: list[tuple[str, list[tuple[datetime, bool]]]] = [
            (f"Eligible{i + 1}", [(old, False)] * (i + 1)) for i in range(ELIGIBLE)
        ]
        plan += [("AllRead", [(old, True)]), ("TooRecent", [(now, False)])]
        for label, notes in plan:
            u = user(label)
            await db.flush()
            users[label] = str(u.id)
            for at, read in notes:
                db.add(
                    Notification(
                        recipient_id=u.id,
                        type="task_assignment",
                        message="demo",
                        is_read=read,
                        created_at=at,
                    )
                )
        await db.commit()
    await engine.dispose()
    STATE.write_text(json.dumps(users, indent=2))
    print(f"[{_ts()}] seeded (unread since {old:%H:%M:%S} UTC = threshold+60s ago):")
    for label, uid in users.items():
        print(f"  {label:<10} {uid}")


async def _status() -> None:
    users = json.loads(STATE.read_text())
    engine, factory = _factory()
    window = timedelta(seconds=settings.UNREAD_REMINDER_WINDOW_SECONDS)
    print(
        f"[{_ts()}] current window starts {window_start_for(_utcnow(), window):%H:%M:%S} UTC "
        f"(window={settings.UNREAD_REMINDER_WINDOW_SECONDS}s)"
    )
    async with factory() as db:
        for label, uid in users.items():
            u = uuid.UUID(uid)
            unread = (
                await db.execute(
                    select(func.count(Notification.id)).where(
                        Notification.recipient_id == u,
                        Notification.is_read.is_(False),
                        Notification.type != REMINDER_NOTIFICATION_TYPE,
                    )
                )
            ).scalar_one()
            rems = (
                (
                    await db.execute(
                        select(NotificationReminder)
                        .where(NotificationReminder.user_id == u)
                        .order_by(NotificationReminder.window_start)
                    )
                )
                .scalars()
                .all()
            )
            windows = ", ".join(f"{r.window_start:%H:%M:%S}" for r in rems) or "-"
            print(
                f"  {label:<10} unread={unread}  reminders={len(rems)}  windows=[{windows}]"
            )
    await engine.dispose()
    r = _redis()
    key = lock_key(LOCK_NAME)
    holder = r.get(key)
    print(
        f"  lock {key}: "
        + (f"HELD token={holder[:8]}… ttl={r.ttl(key)}s" if holder else "free")
    )
    r.close()


def _hold_lock() -> None:
    r = _redis()
    lock = RedisLock(r, LOCK_NAME, ttl_seconds=HOLD)
    if lock.acquire():
        print(
            f"[{_ts()}] holding {lock.key} token={lock.token[:8]}… for {HOLD}s "
            "(simulating a long run; not released, expires by TTL)"
        )
    else:
        print(f"[{_ts()}] lock already held by token={str(r.get(lock.key))[:8]}…")
    r.close()


def _trigger() -> None:
    from app.worker.tasks import send_unread_reminders

    results = [send_unread_reminders.delay() for _ in range(COUNT)]
    print(f"[{_ts()}] enqueued {COUNT} runs at once")
    for i, res in enumerate(results, 1):
        out = res.get(timeout=60)
        keep = {
            k: out[k]
            for k in ("status", "reason", "sent", "duplicates", "run_id")
            if k in out
        }
        print(f"  run {i}: {keep}")


async def _bulk() -> None:
    users = json.loads(STATE.read_text())
    uid = users["TooRecent"]
    engine, _ = _factory()
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO notification (id, recipient_id, type, message, is_read, created_at) "
                "SELECT gen_random_uuid(), :uid, 'bulk', 'bulk', (g % 10 <> 0), "
                "now() at time zone 'utc' - (g || ' seconds')::interval "
                "FROM generate_series(1, :n) g"
            ),
            {"uid": uid, "n": BULK},
        )
        await conn.execute(text("ANALYZE notification"))
    await engine.dispose()
    print(f"[{_ts()}] inserted {BULK} notifications (90% read) and ANALYZEd")


async def _explain() -> None:
    now = _utcnow()
    window = timedelta(seconds=settings.UNREAD_REMINDER_WINDOW_SECONDS)
    params = {
        "cutoff": now - timedelta(seconds=settings.UNREAD_REMINDER_THRESHOLD_SECONDS),
        "oldest": now - timedelta(seconds=settings.UNREAD_REMINDER_MAX_AGE_SECONDS),
        "ws": window_start_for(now, window),
        "lim": settings.UNREAD_REMINDER_BATCH_SIZE,
    }
    sql = text(
        "EXPLAIN (ANALYZE, BUFFERS, COSTS OFF) "
        "SELECT n.recipient_id, count(n.id), min(n.created_at) FROM notification n "
        "WHERE n.is_read = false AND n.created_at < :cutoff AND n.created_at >= :oldest "
        "AND n.type NOT IN ('unread_reminder') AND NOT EXISTS (SELECT 1 FROM "
        "notification_reminder r WHERE r.user_id = n.recipient_id AND r.window_start = :ws) "
        "GROUP BY n.recipient_id ORDER BY n.recipient_id LIMIT :lim"
    )
    engine, _ = _factory()
    async with engine.connect() as conn:
        total = (
            await conn.execute(text("SELECT count(*) FROM notification"))
        ).scalar_one()
        print(f"[{_ts()}] notification rows: {total}")
        for row in await conn.execute(sql, params):
            print("  " + row[0])
    await engine.dispose()


if __name__ == "__main__":
    {
        "seed": lambda: asyncio.run(_seed()),
        "status": lambda: asyncio.run(_status()),
        "hold-lock": _hold_lock,
        "trigger": _trigger,
        "bulk": lambda: asyncio.run(_bulk()),
        "explain": lambda: asyncio.run(_explain()),
    }[MODE]()
