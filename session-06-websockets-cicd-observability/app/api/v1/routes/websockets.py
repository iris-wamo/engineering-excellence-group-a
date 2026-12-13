"""Authenticated project-scoped task-event WebSocket."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, WebSocket

from app.api.dependencies.deps import SessionFactoryDep
from app.auth.permissions import get_project_access
from app.auth.tokens import TokenValidationError, decode_access_token_with_expiry
from app.core.config import settings
from app.db.database import SessionFactory
from app.events.websocket_fanout import ManagedConnection, WebSocketConnectionManager
from app.repositories.user_repository import UserRepository

logger = logging.getLogger("taskflow.websocket")

router = APIRouter()

_CLOSE_UNAUTHENTICATED = 4401
_CLOSE_FORBIDDEN = 4403
_CLOSE_ORIGIN_REJECTED = 4408
_CLOSE_RATE_LIMITED = 4429
_MAX_MESSAGE_BYTES = 64 * 1024
_RATE_LIMIT_WINDOW_SECONDS = 10.0
_RATE_LIMIT_MESSAGES = 60
_TOKEN_CHECK_INTERVAL_SECONDS = 1.0


async def _reject(
    websocket: WebSocket,
    *,
    code: int,
    error_code: str,
    message: str,
    project_id: UUID | None = None,
    accepted: bool = False,
) -> None:
    logger.warning(
        "websocket connection rejected",
        extra={
            "ws_event": "reject",
            "project_id": str(project_id) if project_id else None,
            "error_code": error_code,
            "close_code": code,
        },
    )
    if not accepted:
        await websocket.accept()
    await websocket.send_json({"error": {"code": error_code, "message": message}})
    await websocket.close(code=code, reason=message)


async def _has_project_access(
    session_factory: SessionFactory, project_id: UUID, user_id: UUID
) -> bool:
    async with session_factory() as db:
        current_user = await UserRepository.get_by_id(db, user_id)
        return (
            current_user is not None
            and (await get_project_access(db, project_id, current_user)) is not None
        )


async def _send_error(
    manager: WebSocketConnectionManager,
    connection: ManagedConnection,
    code: str,
    message: str,
) -> None:
    await manager.send(connection, {"error": {"code": code, "message": message}})


async def _reject_active(
    manager: WebSocketConnectionManager,
    connection: ManagedConnection,
    *,
    code: int,
    error_code: str,
    message: str,
) -> None:
    logger.warning(
        "websocket message rejected",
        extra={
            "ws_event": "reject",
            "project_id": str(connection.project_id),
            "connection_id": str(connection.connection_id),
            "error_code": error_code,
            "close_code": code,
        },
    )
    await _send_error(manager, connection, error_code, message)
    await manager.disconnect(connection, code=code, reason=message)


async def _handle_message(
    *,
    raw_message: str,
    session_factory: SessionFactory,
    manager: WebSocketConnectionManager,
    connection: ManagedConnection,
) -> None:
    try:
        message = json.loads(raw_message)
    except (json.JSONDecodeError, RecursionError):
        await _send_error(manager, connection, "INVALID_MESSAGE", "Invalid JSON")
        return

    if not isinstance(message, dict) or not isinstance(message.get("type"), str):
        await _send_error(
            manager,
            connection,
            "INVALID_MESSAGE",
            "Expected a JSON object with a message type",
        )
        return
    if message["type"] != "subscribe":
        await _send_error(
            manager,
            connection,
            "INVALID_MESSAGE",
            "Unknown message type",
        )
        return

    try:
        requested_project_id = UUID(message["project_id"])
    except (KeyError, TypeError, ValueError):
        await _send_error(
            manager,
            connection,
            "INVALID_MESSAGE",
            "Subscribe requires a valid project_id",
        )
        return

    if not await _has_project_access(
        session_factory, requested_project_id, connection.user_id
    ):
        await _reject_active(
            manager,
            connection,
            code=_CLOSE_FORBIDDEN,
            error_code="FORBIDDEN",
            message="Project membership is required",
        )
        return
    if requested_project_id != connection.project_id:
        await _reject_active(
            manager,
            connection,
            code=_CLOSE_FORBIDDEN,
            error_code="FORBIDDEN",
            message="Subscribing to another project is forbidden",
        )
        return

    if await manager.send(
        connection,
        {"type": "subscribed", "project_id": str(connection.project_id)},
    ):
        manager.activate(connection)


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
            project_id=project_id,
        )
        return

    token = websocket.query_params.get("token")
    if not token:
        await _reject(
            websocket,
            code=_CLOSE_UNAUTHENTICATED,
            error_code="UNAUTHENTICATED",
            message="Access token is required",
            project_id=project_id,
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
            project_id=project_id,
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
            project_id=project_id,
        )
        return
    if access is None:
        await _reject(
            websocket,
            code=_CLOSE_FORBIDDEN,
            error_code="FORBIDDEN",
            message="Project membership is required",
            project_id=project_id,
        )
        return

    await websocket.accept()
    manager: WebSocketConnectionManager | None = getattr(
        websocket.app.state, "websocket_manager", None
    )
    if manager is None:
        await _reject(
            websocket,
            code=1013,
            error_code="SERVICE_UNAVAILABLE",
            message="Real-time event service is unavailable",
            project_id=project_id,
            accepted=True,
        )
        return

    connection = await manager.connect(
        websocket, project_id=project_id, user_id=user.id
    )
    message_times: deque[float] = deque()
    try:
        while not connection.closed:
            remaining = (expires_at - datetime.now(UTC)).total_seconds()
            if remaining <= 0:
                await _reject_active(
                    manager,
                    connection,
                    code=_CLOSE_UNAUTHENTICATED,
                    error_code="TOKEN_EXPIRED",
                    message="Access token expired",
                )
                return

            try:
                incoming = await asyncio.wait_for(
                    websocket.receive(),
                    timeout=min(remaining, _TOKEN_CHECK_INTERVAL_SECONDS),
                )
            except TimeoutError:
                continue
            if incoming["type"] == "websocket.disconnect":
                return

            now = time.monotonic()
            while (
                message_times and now - message_times[0] >= _RATE_LIMIT_WINDOW_SECONDS
            ):
                message_times.popleft()
            if len(message_times) >= _RATE_LIMIT_MESSAGES:
                await _reject_active(
                    manager,
                    connection,
                    code=_CLOSE_RATE_LIMITED,
                    error_code="RATE_LIMITED",
                    message="Too many messages on this connection",
                )
                return
            message_times.append(now)

            raw_message = incoming.get("text")
            raw_bytes = (
                raw_message.encode("utf-8")
                if raw_message is not None
                else incoming.get("bytes") or b""
            )
            if len(raw_bytes) > _MAX_MESSAGE_BYTES:
                await _reject_active(
                    manager,
                    connection,
                    code=1009,
                    error_code="MESSAGE_TOO_LARGE",
                    message="WebSocket message exceeds 65536 bytes",
                )
                return
            if raw_message is None:
                await _send_error(
                    manager,
                    connection,
                    "INVALID_MESSAGE",
                    "WebSocket messages must be text JSON",
                )
                continue

            await _handle_message(
                raw_message=raw_message,
                session_factory=session_factory,
                manager=manager,
                connection=connection,
            )
    finally:
        if not connection.closed:
            await manager.disconnect(connection)
