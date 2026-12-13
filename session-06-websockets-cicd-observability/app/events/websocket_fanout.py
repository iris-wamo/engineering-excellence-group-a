"""Per-process WebSocket connection manager and Redis event fan-out."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

from fastapi import WebSocket
from pydantic import ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError
from starlette.websockets import WebSocketDisconnect

from app.events.publisher import TASK_EVENTS_CHANNEL
from app.events.schemas import TaskEvent
from app.observability.metrics import (
    WS_CONNECTIONS,
    WS_MESSAGES_DROPPED,
    WS_MESSAGES_SENT,
)

logger = logging.getLogger("taskflow.websocket")

OUTBOUND_QUEUE_SIZE = 32
SEND_TIMEOUT_SECONDS = 5.0
CLIENT_TOO_SLOW_CLOSE_CODE = 1013


@dataclass(slots=True)
class _OutboundMessage:
    payload: dict[str, Any]
    delivered: asyncio.Future[bool] | None = None


@dataclass(slots=True, eq=False)
class ManagedConnection:
    connection_id: UUID
    project_id: UUID
    user_id: UUID
    websocket: WebSocket
    queue: asyncio.Queue[_OutboundMessage]
    sender_task: asyncio.Task[None] | None = None
    subscribed: bool = False
    closed: bool = False


class WebSocketConnectionManager:
    """Track local project sockets and serialize bounded outbound writes."""

    def __init__(
        self,
        *,
        queue_size: int = OUTBOUND_QUEUE_SIZE,
        send_timeout: float = SEND_TIMEOUT_SECONDS,
    ) -> None:
        self._queue_size = queue_size
        self._send_timeout = send_timeout
        self._connections: dict[UUID, set[ManagedConnection]] = {}

    async def connect(
        self, websocket: WebSocket, *, project_id: UUID, user_id: UUID
    ) -> ManagedConnection:
        connection = ManagedConnection(
            connection_id=uuid4(),
            project_id=project_id,
            user_id=user_id,
            websocket=websocket,
            queue=asyncio.Queue(maxsize=self._queue_size),
        )
        self._connections.setdefault(project_id, set()).add(connection)
        WS_CONNECTIONS.inc()
        connection.sender_task = asyncio.create_task(self._send_loop(connection))
        logger.info(
            "websocket connected",
            extra={
                "ws_event": "connect",
                "project_id": str(project_id),
                "connection_id": str(connection.connection_id),
            },
        )
        return connection

    def activate(self, connection: ManagedConnection) -> None:
        if not connection.closed:
            connection.subscribed = True

    async def send(
        self, connection: ManagedConnection, payload: dict[str, Any]
    ) -> bool:
        """Queue a control message and wait until the socket sends it."""
        if connection.closed:
            return False
        delivered = asyncio.get_running_loop().create_future()
        try:
            connection.queue.put_nowait(
                _OutboundMessage(payload=payload, delivered=delivered)
            )
        except asyncio.QueueFull:
            WS_MESSAGES_DROPPED.inc()
            await self.disconnect(
                connection,
                code=CLIENT_TOO_SLOW_CLOSE_CODE,
                reason="SLOW_CLIENT: outbound queue is full",
            )
            return False
        try:
            return await asyncio.wait_for(delivered, timeout=self._send_timeout + 1)
        except TimeoutError:
            await self.disconnect(
                connection,
                code=CLIENT_TOO_SLOW_CLOSE_CODE,
                reason="SLOW_CLIENT: client did not drain outbound queue",
            )
            return False

    async def broadcast(self, event: TaskEvent) -> None:
        """Fan one validated event out to this process's subscribed project sockets."""
        slow_connections: list[ManagedConnection] = []
        for connection in tuple(self._connections.get(event.project_id, ())):
            if connection.closed or not connection.subscribed:
                continue
            try:
                connection.queue.put_nowait(
                    _OutboundMessage(payload=event.model_dump(mode="json"))
                )
            except asyncio.QueueFull:
                WS_MESSAGES_DROPPED.inc()
                slow_connections.append(connection)
        await asyncio.gather(
            *(
                self.disconnect(
                    connection,
                    code=CLIENT_TOO_SLOW_CLOSE_CODE,
                    reason="SLOW_CLIENT: outbound queue is full",
                )
                for connection in slow_connections
            )
        )

    async def disconnect(
        self,
        connection: ManagedConnection,
        *,
        code: int = 1000,
        reason: str = "Connection closed",
    ) -> None:
        """Remove a socket once, stop its sender, and close it if still open."""
        if connection.closed:
            return
        connection.closed = True
        project_connections = self._connections.get(connection.project_id)
        if project_connections is not None:
            project_connections.discard(connection)
            if not project_connections:
                self._connections.pop(connection.project_id, None)
        WS_CONNECTIONS.dec()

        current_task = asyncio.current_task()
        sender = connection.sender_task
        if sender is not None and sender is not current_task and not sender.done():
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)

        while not connection.queue.empty():
            message = connection.queue.get_nowait()
            WS_MESSAGES_DROPPED.inc()
            self._resolve(message, False)

        try:
            async with asyncio.timeout(1):
                await connection.websocket.close(code=code, reason=reason)
        except (OSError, RuntimeError, WebSocketDisconnect, TimeoutError):
            pass

        logger.info(
            "websocket disconnected",
            extra={
                "ws_event": "disconnect",
                "project_id": str(connection.project_id),
                "connection_id": str(connection.connection_id),
                "close_code": code,
            },
        )

    async def close_all(self) -> None:
        """Close all local sockets during application shutdown."""
        connections = [
            connection
            for project_connections in self._connections.values()
            for connection in tuple(project_connections)
        ]
        await asyncio.gather(
            *(
                self.disconnect(connection, code=1001, reason="Server shutting down")
                for connection in connections
            )
        )

    async def _send_loop(self, connection: ManagedConnection) -> None:
        message: _OutboundMessage | None = None
        try:
            while True:
                message = None
                message = await connection.queue.get()
                try:
                    async with asyncio.timeout(self._send_timeout):
                        await connection.websocket.send_json(message.payload)
                except TimeoutError:
                    self._resolve(message, False)
                    WS_MESSAGES_DROPPED.inc()
                    await self.disconnect(
                        connection,
                        code=CLIENT_TOO_SLOW_CLOSE_CODE,
                        reason="SLOW_CLIENT: send timed out",
                    )
                    return
                except (OSError, RuntimeError, WebSocketDisconnect):
                    self._resolve(message, False)
                    WS_MESSAGES_DROPPED.inc()
                    await self.disconnect(
                        connection, code=1001, reason="Socket send failed"
                    )
                    return
                else:
                    WS_MESSAGES_SENT.inc()
                    self._resolve(message, True)
                    message = None
        except asyncio.CancelledError:
            if message is not None:
                self._resolve(message, False)
                WS_MESSAGES_DROPPED.inc()
            raise

    @staticmethod
    def _resolve(message: _OutboundMessage, delivered: bool) -> None:
        if message.delivered is not None and not message.delivered.done():
            message.delivered.set_result(delivered)


class RedisTaskEventFanout:
    """One Redis Pub/Sub consumer per API process."""

    def __init__(
        self,
        redis: Redis,
        manager: WebSocketConnectionManager,
        *,
        retry_delay: float = 1.0,
        max_retry_delay: float = 10.0,
    ) -> None:
        self._redis = redis
        self._manager = manager
        self._retry_delay = retry_delay
        self._max_retry_delay = max_retry_delay

    async def run(self) -> None:
        delay = self._retry_delay
        while True:
            try:
                async with self._redis.pubsub() as pubsub:
                    await pubsub.subscribe(TASK_EVENTS_CHANNEL)
                    logger.info(
                        "redis task event subscriber ready",
                        extra={"ws_event": "redis_subscriber_ready"},
                    )
                    delay = self._retry_delay
                    async for message in pubsub.listen():
                        if message.get("type") != "message":
                            continue
                        try:
                            event = TaskEvent.model_validate_json(message["data"])
                        except (KeyError, TypeError, ValidationError):
                            logger.warning(
                                "dropping invalid task event from Redis",
                                extra={"ws_event": "invalid_redis_event"},
                            )
                            continue
                        await self._manager.broadcast(event)
            except asyncio.CancelledError:
                raise
            except RedisError as exc:
                logger.warning(
                    "redis task event subscriber disconnected",
                    extra={
                        "ws_event": "redis_subscriber_error",
                        "error_type": type(exc).__name__,
                    },
                )
            await asyncio.sleep(delay)
            delay = min(delay * 2, self._max_retry_delay)
