"""Which release is running.

Public, like the health probes: a deploy agent calls it after starting a new
image and compares ``git_sha`` with the commit it asked for, so a deploy only
counts as done when the new release is the one answering (``/health`` would
also say "ok" if the old container were still serving). It exposes only what
is already public in the image tag: no hostnames, settings or secrets.
"""

from __future__ import annotations

import os

from fastapi import APIRouter, Request
from pydantic import BaseModel

from app.core.config import settings

router = APIRouter(tags=["health"])


class VersionResponse(BaseModel):
    version: str
    git_sha: str
    environment: str


@router.get(
    "/version",
    response_model=VersionResponse,
    summary="Running release",
    description=(
        "Public. The app version, the commit the image was built from "
        '(`"unknown"` when running from source) and the environment name.'
    ),
)
async def version(request: Request) -> VersionResponse:
    return VersionResponse(
        version=request.app.version,
        # Baked in at image build time (Dockerfile ARG GIT_SHA).
        git_sha=os.environ.get("GIT_SHA", "unknown"),
        environment=settings.ENVIRONMENT.value,
    )
