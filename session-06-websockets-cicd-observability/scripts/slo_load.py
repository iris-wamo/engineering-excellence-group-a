from __future__ import annotations

import asyncio
import csv
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.auth.passwords import hash_password
from app.auth.roles import UserRole
from app.auth.tokens import create_access_token
from app.core.config import settings
from app.models.project import Project, ProjectPriority, ProjectStatus
from app.models.project_member import ProjectMember
from app.models.task import Task, TaskPriority, TaskStatus
from app.models.user import User

BASE_URL = os.environ.get("BASE_URL", "http://localhost:8000")
RPS = float(os.environ.get("RPS", "30"))
DURATION = int(os.environ.get("DURATION", "120"))
USERS = int(os.environ.get("USERS", "10"))
TASKS = int(os.environ.get("TASKS", "50"))
OUT = os.environ.get("OUT")

ROUTE = "/tasks/{task_id}"
SLO_P95_SECONDS = 0.25
SLO_ERROR_RATE = 0.01

LOCUSTFILE = Path(__file__).with_name("locustfile_slo.py")


async def _seed() -> tuple[uuid.UUID, list[uuid.UUID]]:
    engine = create_async_engine(settings.DATABASE_URL, echo=False)
    factory = sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:8]
    password = hash_password("LoadPassword123!")
    async with factory() as db:
        owner = User(
            name=f"Load Owner {suffix}",
            username=f"load_owner_{suffix}",
            email=f"load_owner_{suffix}@example.com",
            password_hash=password,
            role=UserRole.MEMBER,
        )
        member = User(
            name=f"Load Member {suffix}",
            username=f"load_member_{suffix}",
            email=f"load_member_{suffix}@example.com",
            password_hash=password,
            role=UserRole.MEMBER,
        )
        db.add_all([owner, member])
        await db.flush()
        project = Project(
            title=f"Load Project {suffix}",
            slug=f"load-{suffix}",
            priority=ProjectPriority.MEDIUM,
            status=ProjectStatus.ACTIVE,
            owner_id=owner.id,
        )
        db.add(project)
        await db.flush()
        db.add(
            ProjectMember(
                project_id=project.id, user_id=member.id, member_role="member"
            )
        )
        tasks = [
            Task(
                title=f"Load Task {suffix} {n}",
                project_id=project.id,
                priority=TaskPriority.MEDIUM,
                status=TaskStatus.TODO,
                assigned_to=member.id,
            )
            for n in range(TASKS)
        ]
        db.add_all(tasks)
        await db.commit()
        result = member.id, [task.id for task in tasks]
    await engine.dispose()
    return result


def _scrape() -> dict[str, float]:
    with urllib.request.urlopen(f"{BASE_URL}/metrics", timeout=10) as response:
        text = response.read().decode()
    samples: dict[str, float] = {}
    for line in text.splitlines():
        if line.startswith("#") or f'route="{ROUTE}"' not in line:
            continue
        if 'method="GET"' not in line:
            continue
        name_labels, value = line.rsplit(" ", 1)
        samples[name_labels] = float(value)
    return samples


def _delta(before: dict[str, float], after: dict[str, float]) -> dict[str, float]:
    return {key: value - before.get(key, 0.0) for key, value in after.items()}


def _server_side(delta: dict[str, float]) -> dict[str, float]:
    total = errors = 0.0
    buckets: dict[float, float] = {}
    for key, value in delta.items():
        if key.startswith("http_requests_total{"):
            total += value
            if 'status_class="5xx"' in key:
                errors += value
        elif key.startswith("http_request_duration_seconds_bucket{"):
            le = key.split('le="', 1)[1].split('"', 1)[0]
            bound = float("inf") if le == "+Inf" else float(le)
            buckets[bound] = buckets.get(bound, 0.0) + value
    p95 = _histogram_quantile(0.95, buckets)
    return {
        "requests": total,
        "errors_5xx": errors,
        "error_rate": errors / total if total else 0.0,
        "p95_seconds": p95,
    }


def _histogram_quantile(q: float, buckets: dict[float, float]) -> float:
    ordered = sorted(buckets.items())
    if not ordered or ordered[-1][1] == 0:
        return float("nan")
    rank = q * ordered[-1][1]
    lower_bound, lower_count = 0.0, 0.0
    for bound, count in ordered:
        if count >= rank:
            if bound == float("inf"):
                return lower_bound
            if count == lower_count:
                return bound
            return lower_bound + (bound - lower_bound) * (rank - lower_count) / (
                count - lower_count
            )
        lower_bound, lower_count = bound, count
    return ordered[-1][0]


def _run_locust(token: str, task_ids: list[uuid.UUID], workdir: Path) -> dict:
    env = {
        **os.environ,
        "LOAD_TOKEN": token,
        "LOAD_TASK_IDS": ",".join(str(task_id) for task_id in task_ids),
        "LOAD_RPS_PER_USER": str(RPS / USERS),
    }
    prefix = workdir / "locust"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "locust",
            "-f",
            str(LOCUSTFILE),
            "--headless",
            "--host",
            BASE_URL,
            "--users",
            str(USERS),
            "--spawn-rate",
            str(USERS),
            "--run-time",
            f"{DURATION}s",
            "--csv",
            str(prefix),
            "--only-summary",
            "--loglevel",
            "WARNING",
        ],
        env=env,
        check=False,
    )
    with open(f"{prefix}_stats.csv", newline="") as handle:
        rows = {row["Name"]: row for row in csv.DictReader(handle)}
    row = rows["Aggregated"]
    return {
        "requests": int(row["Request Count"]),
        "failures": int(row["Failure Count"]),
        "rps": float(row["Requests/s"]),
        "p50_ms": float(row["50%"]),
        "p95_ms": float(row["95%"]),
        "p99_ms": float(row["99%"]),
        "max_ms": float(row["Max Response Time"]),
    }


def main() -> None:
    member_id, task_ids = asyncio.run(_seed())
    token = create_access_token(member_id, UserRole.MEMBER).token

    before = _scrape()
    started = time.time()
    with tempfile.TemporaryDirectory() as workdir:
        client = _run_locust(token, task_ids, Path(workdir))
    elapsed = time.time() - started
    server = _server_side(_delta(before, _scrape()))

    summary = {
        "endpoint": f"GET {ROUTE}",
        "target_rps": RPS,
        "duration_seconds": DURATION,
        "users": USERS,
        "elapsed_seconds": round(elapsed, 1),
        "slo": {"p95_seconds": SLO_P95_SECONDS, "error_rate": SLO_ERROR_RATE},
        "client": client,
        "server": server,
        "p95_met": server["p95_seconds"] <= SLO_P95_SECONDS,
        "error_rate_met": server["error_rate"] <= SLO_ERROR_RATE,
    }
    print(json.dumps(summary, indent=2))
    if OUT:
        Path(OUT).write_text(json.dumps(summary, indent=2) + "\n")


if __name__ == "__main__":
    main()
