from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import statistics
import subprocess
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import websockets
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.auth.passwords import hash_password
from app.auth.roles import UserRole
from app.auth.tokens import create_access_token
from app.core.config import settings
from app.models.project import Project, ProjectPriority, ProjectStatus
from app.models.project_member import ProjectMember
from app.models.task import Task, TaskPriority, TaskStatus
from app.models.user import User

WATCHED_METRICS = (
    "ws_messages_sent_total",
    'http_requests_total{method="PATCH",route="/tasks/{task_id}/status",status_class="2xx"}',
    'http_requests_total{method="POST",route="/tasks/{task_id}/assign",status_class="2xx"}',
    'http_requests_total{method="GET",route="/tasks/summary",status_class="2xx"}',
)
WATCHED_WORKER_METRICS = (
    'celery_task_succeeded_total{task_name="taskflow.send_assignment_notification"}',
)


# Each tick needs a fresh TODO task. They are created this many at a time as the run uses
# them, so a long or open-ended run (make incident-drive) never inserts more than it needs.
TASK_BATCH = 50


@dataclass
class Seed:
    project_id: uuid.UUID
    owner_id: uuid.UUID
    owner_token: str
    member_id: uuid.UUID
    engine: AsyncEngine
    factory: async_sessionmaker[AsyncSession]
    label: str
    task_ids: deque[uuid.UUID] = field(default_factory=deque)
    created: int = 0

    async def next_task(self) -> uuid.UUID:
        if not self.task_ids:
            await self._add_tasks(TASK_BATCH)
        return self.task_ids.popleft()

    async def _add_tasks(self, count: int) -> None:
        async with self.factory() as db:
            rows = [
                Task(
                    title=f"Incident Task {self.label} {self.created + n}",
                    project_id=self.project_id,
                    priority=TaskPriority.MEDIUM,
                    status=TaskStatus.TODO,
                    assigned_to=self.owner_id,
                )
                for n in range(count)
            ]
            db.add_all(rows)
            await db.commit()
        self.created += count
        self.task_ids.extend(row.id for row in rows)


@dataclass
class Run:
    started: float = field(default_factory=time.monotonic)
    phase: str = "baseline"
    marks: dict[str, float] = field(default_factory=dict)
    ticks: list[dict[str, Any]] = field(default_factory=list)
    metrics: dict[str, dict[str, float]] = field(default_factory=dict)

    def elapsed(self) -> float:
        return round(time.monotonic() - self.started, 2)


async def seed() -> Seed:
    """The owner, the assignee and their project; tasks come from Seed.next_task()."""
    if not settings.DATABASE_URL:
        raise SystemExit("DATABASE_URL is not configured")
    engine = create_async_engine(settings.DATABASE_URL, echo=False)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:8]
    password = hash_password("IncidentPassword123!")
    async with factory() as db:
        owner = User(
            name=f"Incident Owner {suffix}",
            username=f"incident_owner_{suffix}",
            email=f"incident_owner_{suffix}@example.com",
            password_hash=password,
            role=UserRole.MEMBER,
        )
        member = User(
            name=f"Incident Member {suffix}",
            username=f"incident_member_{suffix}",
            email=f"incident_member_{suffix}@example.com",
            password_hash=password,
            role=UserRole.MEMBER,
        )
        db.add_all([owner, member])
        await db.flush()
        project = Project(
            title=f"Incident Project {suffix}",
            slug=f"incident-{suffix}",
            priority=ProjectPriority.MEDIUM,
            status=ProjectStatus.ACTIVE,
            owner_id=owner.id,
        )
        db.add(project)
        await db.flush()
        db.add_all(
            [
                ProjectMember(
                    project_id=project.id, user_id=owner.id, member_role="manager"
                ),
                ProjectMember(
                    project_id=project.id, user_id=member.id, member_role="member"
                ),
            ]
        )
        await db.commit()
        result = Seed(
            project_id=project.id,
            owner_id=owner.id,
            owner_token=create_access_token(owner.id, UserRole.MEMBER).token,
            member_id=member.id,
            engine=engine,
            factory=factory,
            label=suffix,
        )
    # The first batch now, so the baseline doesn't start with a pause for inserts
    await result._add_tasks(TASK_BATCH)
    return result


class EventListener:
    def __init__(self, url: str, origin: str, project_id: uuid.UUID) -> None:
        self.url = url
        self.origin = origin
        self.project_id = str(project_id)
        self.received: dict[str, float] = {}
        self.connected = False
        self.reconnects = 0
        self._waiters: dict[str, asyncio.Event] = {}

    def expect(self, task_id: str) -> asyncio.Event:
        event = self._waiters.setdefault(task_id, asyncio.Event())
        if task_id in self.received:
            event.set()
        return event

    async def run(self) -> None:
        delay = 1.0
        while True:
            try:
                async with websockets.connect(self.url, origin=self.origin) as socket:
                    await socket.send(
                        json.dumps({"type": "subscribe", "project_id": self.project_id})
                    )
                    async for raw in socket:
                        message = json.loads(raw)
                        if message.get("type") == "subscribed":
                            self.connected = True
                            delay = 1.0
                            continue
                        task_id = message.get("task_id")
                        if task_id:
                            self.received.setdefault(task_id, time.monotonic())
                            self.expect(task_id).set()
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            self.connected = False
            self.reconnects += 1
            await asyncio.sleep(delay)
            delay = min(delay * 2, 10.0)


def _parse_metrics(text: str, names: tuple[str, ...]) -> dict[str, float]:
    values = dict.fromkeys(names, 0.0)
    for line in text.splitlines():
        if line.startswith("#") or " " not in line:
            continue
        key, value = line.rsplit(" ", 1)
        if key in values:
            values[key] = float(value)
    return values


async def scrape(
    client: httpx.AsyncClient, base_url: str, worker_url: str | None
) -> dict[str, float]:
    values: dict[str, float] = {}
    headers = {}
    if os.environ.get("METRICS_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['METRICS_TOKEN']}"
    with contextlib.suppress(httpx.HTTPError):
        response = await client.get(f"{base_url}/metrics", headers=headers, timeout=5)
        values.update(_parse_metrics(response.text, WATCHED_METRICS))
    if worker_url:
        with contextlib.suppress(httpx.HTTPError):
            response = await client.get(worker_url, timeout=5)
            values.update(_parse_metrics(response.text, WATCHED_WORKER_METRICS))
    return values


async def tick(
    client: httpx.AsyncClient,
    listener: EventListener,
    seed_data: Seed,
    task_id: uuid.UUID,
    run: Run,
    event_timeout: float,
) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {seed_data.owner_token}"}
    row: dict[str, Any] = {
        "t": run.elapsed(),
        "at": datetime.now(UTC).isoformat(timespec="milliseconds"),
        "phase": run.phase,
    }

    with contextlib.suppress(httpx.HTTPError):
        await client.get("/tasks/summary", headers=headers, timeout=10)
    start = time.monotonic()
    try:
        response = await client.get("/tasks/summary", headers=headers, timeout=10)
        row["summary_status"] = response.status_code
        row["summary_cache"] = response.headers.get("X-Cache", "MISS")
    except httpx.HTTPError as exc:
        row["summary_status"] = type(exc).__name__
    row["summary_ms"] = round((time.monotonic() - start) * 1000, 1)

    waiter = listener.expect(str(task_id))
    start = time.monotonic()
    try:
        response = await client.patch(
            f"/tasks/{task_id}/status",
            json={"status": "in_progress"},
            headers=headers,
            timeout=10,
        )
        row["status_update"] = response.status_code
        row["request_id"] = response.headers.get("X-Request-ID")
    except httpx.HTTPError as exc:
        row["status_update"] = type(exc).__name__
    row["status_update_ms"] = round((time.monotonic() - start) * 1000, 1)
    try:
        await asyncio.wait_for(waiter.wait(), timeout=event_timeout)
        row["ws_event_ms"] = round((listener.received[str(task_id)] - start) * 1000, 1)
        row["ws_delivered"] = True
    except TimeoutError:
        row["ws_delivered"] = False
    row["ws_connected"] = listener.connected

    start = time.monotonic()
    try:
        response = await client.post(
            f"/tasks/{task_id}/assign",
            json={"assignee_id": str(seed_data.member_id)},
            headers=headers,
            timeout=10,
        )
        row["assign"] = response.status_code
        if response.status_code == 200:
            row["notification_queued"] = response.json().get("notification_queued")
    except httpx.HTTPError as exc:
        row["assign"] = type(exc).__name__
    row["assign_ms"] = round((time.monotonic() - start) * 1000, 1)

    try:
        response = await client.get("/health/ready", timeout=5)
        row["ready"] = response.status_code
        row["ready_failing"] = response.json().get("failing", [])
    except httpx.HTTPError as exc:
        row["ready"] = type(exc).__name__
    return row


def _healthy(row: dict[str, Any]) -> dict[str, bool]:
    return {
        "readiness": row.get("ready") == 200,
        "ws_delivery": bool(row.get("ws_delivered")),
        "notification_queued": row.get("notification_queued") is True,
        "summary_cached": row.get("summary_cache") == "HIT",
        "status_update_ok": row.get("status_update") == 200,
    }


def _first(ticks: list[dict[str, Any]], after: float, signal: str, value: bool):
    for row in ticks:
        if row["t"] >= after and _healthy(row)[signal] is value:
            return row["t"]
    return None


def summarize(run: Run, scrape_interval: float, alert_for: float) -> dict[str, Any]:
    phases: dict[str, Any] = {}
    for phase in ("baseline", "outage", "recovery"):
        rows = [row for row in run.ticks if row["phase"] == phase]
        if not rows:
            continue
        summary_ms = [row["summary_ms"] for row in rows]
        phases[phase] = {
            "ticks": len(rows),
            "status_update_2xx": sum(row.get("status_update") == 200 for row in rows),
            "ws_delivered": sum(bool(row.get("ws_delivered")) for row in rows),
            "notification_queued": sum(
                row.get("notification_queued") is True for row in rows
            ),
            "assign_2xx": sum(row.get("assign") == 200 for row in rows),
            "summary_cache_hits": sum(
                row.get("summary_cache") == "HIT" for row in rows
            ),
            "summary_ms_p50": round(statistics.median(summary_ms), 1),
            "summary_ms_max": max(summary_ms),
            "ready_200": sum(row.get("ready") == 200 for row in rows),
        }

    down = run.marks.get("fault_injected")
    up = run.marks.get("restored")
    timeline: dict[str, Any] = {"fault_injected_t": down, "restored_t": up}
    if down is not None:
        for signal in (
            "readiness",
            "ws_delivery",
            "notification_queued",
            "summary_cached",
        ):
            timeline[f"{signal}_broken_after_s"] = _delta(
                _first(run.ticks, down, signal, False), down
            )
    if up is not None:
        for signal in (
            "readiness",
            "ws_delivery",
            "notification_queued",
            "summary_cached",
        ):
            timeline[f"{signal}_restored_after_s"] = _delta(
                _first(run.ticks, up, signal, True), up
            )

    detection = None
    ready_broken = timeline.get("readiness_broken_after_s")
    if ready_broken is not None:
        detection = {
            "alert": "TaskflowApiNotReady",
            "rule": f"probe_success == 0 for {alert_for:.0f}s",
            "readiness_failed_after_s": ready_broken,
            "fires_earliest_after_s": round(ready_broken + alert_for, 1),
            "fires_latest_after_s": round(
                ready_broken + scrape_interval + alert_for + scrape_interval, 1
            ),
        }

    metric_deltas: dict[str, Any] = {}
    names = sorted({name for snapshot in run.metrics.values() for name in snapshot})
    for name in names:
        metric_deltas[name] = {
            phase: round(
                run.metrics.get(end, {}).get(name, 0.0)
                - run.metrics.get(begin, {}).get(name, 0.0),
                1,
            )
            for phase, begin, end in (
                ("baseline", "start", "fault_injected"),
                ("outage", "fault_injected", "restored"),
                ("recovery", "restored", "end"),
            )
            if begin in run.metrics and end in run.metrics
        }
    return {
        "phases": phases,
        "timeline": timeline,
        "detection": detection,
        "metric_deltas": metric_deltas,
    }


def _delta(value: float | None, origin: float) -> float | None:
    return None if value is None else round(value - origin, 1)


def _run_command(command: str | None) -> None:
    if command:
        subprocess.run(command, shell=True, check=False)


async def main(args: argparse.Namespace) -> None:
    seed_data = await seed()
    ws_base = args.base_url.replace("http://", "ws://").replace("https://", "wss://")
    listener = EventListener(
        f"{ws_base}/ws/projects/{seed_data.project_id}?token={seed_data.owner_token}",
        args.origin,
        seed_data.project_id,
    )
    listen_task = asyncio.create_task(listener.run())
    run = Run()
    out_dir = Path(args.out) if args.out else None
    if out_dir:
        out_dir.mkdir(parents=True, exist_ok=True)
    timeline_file = (out_dir / "timeline.jsonl").open("w") if out_dir else None

    async with httpx.AsyncClient(base_url=args.base_url) as client:
        for _ in range(50):
            if listener.connected:
                break
            await asyncio.sleep(0.2)
        run.metrics["start"] = await scrape(client, args.base_url, args.worker_metrics)

        schedule = [
            ("baseline", args.baseline, None),
            ("outage", args.outage, args.down_cmd),
            ("recovery", args.recovery, args.up_cmd),
        ]
        for phase, duration, command in schedule:
            if phase == "outage":
                run.metrics["fault_injected"] = await scrape(
                    client, args.base_url, args.worker_metrics
                )
                run.marks["fault_injected"] = run.elapsed()
                print(f"--- t={run.elapsed()}s injecting fault: {command}", flush=True)
                _run_command(command)
            if phase == "recovery":
                run.metrics["restored"] = await scrape(
                    client, args.base_url, args.worker_metrics
                )
                run.marks["restored"] = run.elapsed()
                print(f"--- t={run.elapsed()}s restoring: {command}", flush=True)
                _run_command(command)
            run.phase = phase
            phase_end = time.monotonic() + duration
            while time.monotonic() < phase_end:
                tick_start = time.monotonic()
                task_id = await seed_data.next_task()
                row = await tick(
                    client, listener, seed_data, task_id, run, args.event_timeout
                )
                run.ticks.append(row)
                line = json.dumps(row)
                print(line, flush=True)
                if timeline_file:
                    timeline_file.write(line + "\n")
                await asyncio.sleep(
                    max(0.0, args.interval - (time.monotonic() - tick_start))
                )
        await asyncio.sleep(3)
        run.metrics["end"] = await scrape(client, args.base_url, args.worker_metrics)

    await seed_data.engine.dispose()
    listen_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await listen_task
    if timeline_file:
        timeline_file.close()
    report = summarize(run, args.scrape_interval, args.alert_for)
    report["websocket_reconnects"] = listener.reconnects
    print(json.dumps(report, indent=2))
    if out_dir:
        (out_dir / "summary.json").write_text(json.dumps(report, indent=2) + "\n")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Drive user actions through a Redis outage"
    )
    parser.add_argument(
        "--base-url", default=os.environ.get("BASE_URL", "http://localhost:8000")
    )
    parser.add_argument(
        "--origin", default=os.environ.get("WS_ORIGIN", "http://localhost:3000")
    )
    parser.add_argument(
        "--worker-metrics", default=os.environ.get("WORKER_METRICS_URL")
    )
    parser.add_argument("--baseline", type=float, default=60)
    parser.add_argument("--outage", type=float, default=120)
    parser.add_argument("--recovery", type=float, default=60)
    parser.add_argument("--interval", type=float, default=2)
    parser.add_argument("--event-timeout", type=float, default=2)
    parser.add_argument("--down-cmd")
    parser.add_argument("--up-cmd")
    parser.add_argument("--out")
    parser.add_argument("--scrape-interval", type=float, default=15)
    parser.add_argument("--alert-for", type=float, default=60)
    return parser.parse_args()


if __name__ == "__main__":
    asyncio.run(main(parse_args()))
