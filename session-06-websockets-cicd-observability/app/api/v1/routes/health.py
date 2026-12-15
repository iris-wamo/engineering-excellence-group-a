"""Liveness and readiness probes.

Both routes are public: orchestrators, the CI smoke test and the S6-03 release
script call them without a token. Neither response includes connection
strings, hostnames or exception messages, only dependency names and a status.

- ``/health/live`` answers "is the process up?". It touches no dependency, so a
  Postgres or Redis outage never makes an orchestrator restart a healthy
  process.
- ``/health/ready`` answers "can this instance serve traffic?". It checks
  Postgres and Redis and returns 503 naming each failing dependency, so a
  release can roll back and a load balancer can stop routing to it.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from typing import Literal

from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import text

from app.db.database import engine

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/health", tags=["health"])

# Each dependency check gets its own deadline so a hung dependency still
# produces a fast 503 instead of a probe timeout.
READINESS_CHECK_TIMEOUT_SECONDS = 2.0

CheckStatus = Literal["ok", "unavailable"]


class LivenessResponse(BaseModel):
    status: Literal["ok"]
    version: str
    commit: str


class ReadinessResponse(BaseModel):
    status: Literal["ready", "not_ready"]
    checks: dict[str, CheckStatus]
    failing: list[str]


async def _check_postgres(_request: Request) -> None:
    async with engine.connect() as connection:
        await connection.execute(text("SELECT 1"))


async def _check_redis(request: Request) -> None:
    client = getattr(request.app.state, "redis", None)
    if client is None:
        raise RuntimeError("Redis client is not initialised")
    await client.ping()


async def _run_check(
    name: str, check: Callable[[Request], Awaitable[None]], request: Request
) -> CheckStatus:
    try:
        async with asyncio.timeout(READINESS_CHECK_TIMEOUT_SECONDS):
            await check(request)
    except Exception as exc:  # any failure, including timeouts, means not ready
        logger.warning(
            "readiness check failed",
            extra={"dependency": name, "error_type": type(exc).__name__},
        )
        return "unavailable"
    return "ok"


@router.get(
    "/live",
    response_model=LivenessResponse,
    summary="Liveness probe",
    description="Public. 200 while the process is running. Checks no dependencies.",
)
async def liveness(request: Request) -> LivenessResponse:
    return LivenessResponse(
        status="ok",
        version=request.app.version,
        # Baked in at image build time; "unknown" when running from source.
        commit=os.environ.get("GIT_SHA", "unknown"),
    )


@router.get(
    "/ready",
    response_model=ReadinessResponse,
    summary="Readiness probe",
    description=(
        "Public. Checks Postgres and Redis. 200 when both respond; 503 with "
        "the failing dependencies listed in `failing` otherwise."
    ),
    responses={503: {"model": ReadinessResponse, "description": "Not ready"}},
)
async def readiness(request: Request) -> JSONResponse:
    checks: dict[str, Callable[[Request], Awaitable[None]]] = {
        "postgres": _check_postgres,
        "redis": _check_redis,
    }
    results = await asyncio.gather(
        *(_run_check(name, check, request) for name, check in checks.items())
    )
    statuses: dict[str, CheckStatus] = dict(zip(checks, results, strict=True))
    failing = [name for name, result in statuses.items() if result != "ok"]
    body = ReadinessResponse(
        status="not_ready" if failing else "ready",
        checks=statuses,
        failing=failing,
    )
    return JSONResponse(
        status_code=(
            status.HTTP_503_SERVICE_UNAVAILABLE if failing else status.HTTP_200_OK
        ),
        content=body.model_dump(),
    )
