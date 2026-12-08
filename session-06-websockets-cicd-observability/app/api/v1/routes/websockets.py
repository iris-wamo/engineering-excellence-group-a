"""Authenticated project-scoped task-event WebSocket."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from pydantic import ValidationError
from redis.asyncio import Redis

from app.api.dependencies.deps import SessionFactoryDep
from app.auth.permissions import get_project_access
from app.auth.tokens import TokenValidationError, decode_access_token_with_expiry
from app.core.config import settings
from app.db.database import SessionFactory
from app.events.publisher import TASK_EVENTS_CHANNEL
from app.events.schemas import TaskEvent
from app.models.user import User
from app.repositories.user_repository import UserRepository

logger = logging.getLogger("taskflow.websocket")

router = APIRouter()

_CLOSE_UNAUTHENTICATED = 4401
_CLOSE_FORBIDDEN = 4403
_CLOSE_INVALID_MESSAGE = 4400
_CLOSE_ORIGIN_REJECTED = 4408


async def _reject(
    websocket: WebSocket,
    *,
    code: int,
    error_code: str,
    message: str,
    accepted: bool = False,
) -> None:
    if not accepted:
        await websocket.accept()
    await websocket.send_json({"error": {"code": error_code, "message": message}})
    await websocket.close(code=code, reason=message)


async def _has_project_access(
    session_factory: SessionFactory, project_id: UUID, user: User
) -> bool:
    async with session_factory() as db:
        current_user = await UserRepository.get_by_id(db, user.id)
        return (
            current_user is not None
            and (await get_project_access(db, project_id, current_user)) is not None
        )


@router.websocket("/ws/projects/{project_id}")
async def project_task_events(
    websocket: WebSocket,
    project_id: UUID,
    session_factory: SessionFactoryDep,
) -> None:
    """Stream task events after the client subscribes to its authorized project."""
    origin = websocket.headers.get("origin")
    if origin not in settings.websocket_allowed_origins:
        await _reject(
            websocket,
            code=_CLOSE_ORIGIN_REJECTED,
            error_code="ORIGIN_NOT_ALLOWED",
            message="WebSocket origin is not allowed",
        )
        return

    token = websocket.query_params.get("token")
    if not token:
        await _reject(
            websocket,
            code=_CLOSE_UNAUTHENTICATED,
            error_code="UNAUTHENTICATED",
            message="Access token is required",
        )
        return
    try:
        user_id, expires_at = decode_access_token_with_expiry(token)
    except TokenValidationError:
        await _reject(
            websocket,
            code=_CLOSE_UNAUTHENTICATED,
            error_code="UNAUTHENTICATED",
            message="Access token is invalid or expired",
        )
        return

    async with session_factory() as db:
        user = await UserRepository.get_by_id(db, user_id)
        access = (
            await get_project_access(db, project_id, user) if user is not None else None
        )
    if user is None:
        await _reject(
            websocket,
            code=_CLOSE_UNAUTHENTICATED,
            error_code="UNAUTHENTICATED",
            message="Access token is invalid or expired",
        )
        return
    if access is None:
        await _reject(
            websocket,
            code=_CLOSE_FORBIDDEN,
            error_code="FORBIDDEN",
            message="Project membership is required",
        )
        return

    await websocket.accept()
    redis: Redis | None = getattr(websocket.app.state, "redis", None)
    if redis is None:
        await _reject(
            websocket,
            code=1013,
            error_code="SERVICE_UNAVAILABLE",
            message="Real-time event service is unavailable",
            accepted=True,
        )
        return

    subscribed = asyncio.Event()
    receive_task = asyncio.create_task(websocket.receive_text())
    event_task: asyncio.Task | None = None
    try:
        async with redis.pubsub() as pubsub:
            await pubsub.subscribe(TASK_EVENTS_CHANNEL)
            while True:
                remaining = (expires_at - datetime.now(UTC)).total_seconds()
                if remaining <= 0:
                    await _reject(
                        websocket,
                        code=_CLOSE_UNAUTHENTICATED,
                        error_code="TOKEN_EXPIRED",
                        message="Access token expired",
                        accepted=True,
                    )
                    return

                if event_task is None:
                    event_task = asyncio.create_task(
                        pubsub.get_message(
                            ignore_subscribe_messages=True,
                            timeout=min(remaining, 1.0),
                        )
                    )
                done, _pending = await asyncio.wait(
                    {receive_task, event_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )

                if receive_task in done:
                    try:
                        raw_message = receive_task.result()
                    except WebSocketDisconnect:
                        return
                    receive_task = asyncio.create_task(websocket.receive_text())
                    try:
                        message = json.loads(raw_message)
                        if (
                            not isinstance(message, dict)
                            or message.get("type") != "subscribe"
                        ):
                            raise ValueError
                        message_project_id = UUID(message["project_id"])
                    except (AttributeError, KeyError, TypeError, ValueError):
                        await _reject(
                            websocket,
                            code=_CLOSE_INVALID_MESSAGE,
                            error_code="INVALID_MESSAGE",
                            message=("Expected a subscribe message with a project_id"),
                            accepted=True,
                        )
                        return

                    if not await _has_project_access(
                        session_factory, message_project_id, user
                    ):
                        await _reject(
                            websocket,
                            code=_CLOSE_FORBIDDEN,
                            error_code="FORBIDDEN",
                            message="Project membership is required",
                            accepted=True,
                        )
                        return
                    if message_project_id != project_id:
                        await _reject(
                            websocket,
                            code=_CLOSE_FORBIDDEN,
                            error_code="FORBIDDEN",
                            message="Subscribing to another project is forbidden",
                            accepted=True,
                        )
                        return
                    subscribed.set()
                    await websocket.send_json(
                        {"type": "subscribed", "project_id": str(project_id)}
                    )

                if event_task in done and subscribed.is_set():
                    raw_event = event_task.result()
                    event_task = None
                    if raw_event and raw_event.get("type") == "message":
                        try:
                            event = TaskEvent.model_validate_json(raw_event["data"])
                        except (ValidationError, TypeError):
                            logger.warning("dropping invalid task event from Redis")
                        else:
                            if event.project_id == project_id:
                                await websocket.send_json(event.model_dump(mode="json"))
                elif event_task in done:
                    event_task = None
    finally:
        receive_task.cancel()
        if event_task is not None:
            event_task.cancel()
            await asyncio.gather(receive_task, event_task, return_exceptions=True)
        else:
            await asyncio.gather(receive_task, return_exceptions=True)
