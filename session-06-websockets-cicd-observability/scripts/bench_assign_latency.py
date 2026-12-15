"""Measure POST /tasks/{id}/assign latency against a running API (S5-09).

Seeds an admin, a project with two members and one task directly in the
database, then reassigns the task back and forth N times over HTTP and reports
latency percentiles. Run it once before and once after a change to compare.

Usage (API must be running, e.g. ``make run``):
    uv run python -m scripts.bench_assign_latency
    N=300 WARMUP=20 BASE_URL=http://localhost:8000 LABEL=after \
        uv run python -m scripts.bench_assign_latency

Writes a JSON summary to ``OUT`` when that variable is set.
"""

from __future__ import annotations

import asyncio
import json
import os
import statistics
import time
import uuid

import httpx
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
N = int(os.environ.get("N", "200"))
WARMUP = int(os.environ.get("WARMUP", "20"))
LABEL = os.environ.get("LABEL", "run")
OUT = os.environ.get("OUT")


async def _seed() -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    """Return (admin_id, task_id, member_a_id, member_b_id)."""
    engine = create_async_engine(settings.DATABASE_URL, echo=False)
    factory = sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:8]
    pw = hash_password("BenchPassword123!")
    async with factory() as db:
        admin = User(
            name=f"Bench Admin {suffix}",
            username=f"bench_admin_{suffix}",
            email=f"bench_admin_{suffix}@example.com",
            password_hash=pw,
            role=UserRole.ADMIN,
        )
        a = User(
            name=f"Bench A {suffix}",
            username=f"bench_a_{suffix}",
            email=f"bench_a_{suffix}@example.com",
            password_hash=pw,
            role=UserRole.MEMBER,
        )
        b = User(
            name=f"Bench B {suffix}",
            username=f"bench_b_{suffix}",
            email=f"bench_b_{suffix}@example.com",
            password_hash=pw,
            role=UserRole.MEMBER,
        )
        db.add_all([admin, a, b])
        await db.flush()
        project = Project(
            title=f"Bench Project {suffix}",
            slug=f"bench-{suffix}",
            priority=ProjectPriority.MEDIUM,
            status=ProjectStatus.ACTIVE,
            owner_id=admin.id,
        )
        db.add(project)
        await db.flush()
        db.add_all(
            [
                ProjectMember(
                    project_id=project.id, user_id=a.id, member_role="member"
                ),
                ProjectMember(
                    project_id=project.id, user_id=b.id, member_role="member"
                ),
            ]
        )
        task = Task(
            title=f"Bench Task {suffix}",
            project_id=project.id,
            priority=TaskPriority.MEDIUM,
            status=TaskStatus.TODO,
        )
        db.add(task)
        await db.commit()
        ids = (admin.id, task.id, a.id, b.id)
    await engine.dispose()
    return ids


def _pct(values: list[float], p: float) -> float:
    ordered = sorted(values)
    k = max(0, min(len(ordered) - 1, round(p / 100 * (len(ordered) - 1))))
    return ordered[k]


def main() -> None:
    admin_id, task_id, a_id, b_id = asyncio.run(_seed())
    token = create_access_token(admin_id, UserRole.ADMIN).token
    headers = {"Authorization": f"Bearer {token}"}
    url = f"{BASE_URL}/tasks/{task_id}/assign"

    samples: list[float] = []
    with httpx.Client(headers=headers, timeout=30) as client:
        for i in range(WARMUP + N):
            assignee = a_id if i % 2 == 0 else b_id
            start = time.perf_counter()
            resp = client.post(url, json={"assignee_id": str(assignee)})
            elapsed_ms = (time.perf_counter() - start) * 1000
            if resp.status_code != 200:
                raise SystemExit(f"request {i} failed: {resp.status_code} {resp.text}")
            if i >= WARMUP:
                samples.append(elapsed_ms)

    summary = {
        "label": LABEL,
        "task_id": str(task_id),
        "requests": N,
        "warmup": WARMUP,
        "mean_ms": round(statistics.mean(samples), 2),
        "p50_ms": round(_pct(samples, 50), 2),
        "p95_ms": round(_pct(samples, 95), 2),
        "p99_ms": round(_pct(samples, 99), 2),
        "min_ms": round(min(samples), 2),
        "max_ms": round(max(samples), 2),
    }
    print(json.dumps(summary, indent=2))
    if OUT:
        with open(OUT, "w") as fh:
            json.dump(summary, fh, indent=2)


if __name__ == "__main__":
    main()
