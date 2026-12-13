from __future__ import annotations

import asyncio
import logging
import uuid

import pytest
from prometheus_client import REGISTRY

from app.core.logging_config import configure_taskflow_websocket_logging
from app.events.publisher import TASK_EVENTS_CHANNEL
from app.events.schemas import TaskEvent, TaskEventType
from app.events.websocket_fanout import (
    CLIENT_TOO_SLOW_CLOSE_CODE,
    RedisTaskEventFanout,
    WebSocketConnectionManager,
)


class _Socket:
    def __init__(self, *, block_sends: bool = False):
        self.sent: list[dict] = []
        self.close_code: int | None = None
        self.send_started = asyncio.Event()
        self.release_send = asyncio.Event()
        self.block_sends = block_sends

    async def send_json(self, payload):
        self.send_started.set()
        if self.block_sends:
            await self.release_send.wait()
        self.sent.append(payload)

    async def close(self, *, code: int, reason: str):
        self.close_code = code
        self.close_reason = reason


def _event(project_id: uuid.UUID | None = None) -> TaskEvent:
    return TaskEvent(
        type=TaskEventType.STATUS_CHANGED,
        actor_id=uuid.uuid4(),
        task_id=uuid.uuid4(),
        project_id=project_id or uuid.uuid4(),
    )


@pytest.mark.asyncio
async def test_connection_lifecycle_logs_include_context(caplog):
    configure_taskflow_websocket_logging()
    logger = logging.getLogger("taskflow.websocket")
    logger.addHandler(caplog.handler)
    manager = WebSocketConnectionManager()
    project_id = uuid.uuid4()

    try:
        connection = await manager.connect(
            _Socket(), project_id=project_id, user_id=uuid.uuid4()
        )
        await manager.disconnect(connection, code=4403, reason="FORBIDDEN")
    finally:
        logger.removeHandler(caplog.handler)

    records = {
        record.ws_event: record
        for record in caplog.records
        if record.name == "taskflow.websocket"
    }
    assert logger.level == logging.INFO
    assert records["connect"].project_id == str(project_id)
    assert records["disconnect"].project_id == str(project_id)
    assert records["disconnect"].close_code == 4403

    formatter = next(
        handler.formatter
        for handler in logger.handlers
        if handler.get_name() == "taskflow.websocket"
    )
    assert formatter is not None
    formatted = formatter.format(records["disconnect"])
    assert f"project_id={project_id}" in formatted
    assert "close_code=4403" in formatted


@pytest.mark.asyncio
async def test_manager_broadcasts_only_to_subscribed_sockets_in_project():
    manager = WebSocketConnectionManager()
    project_id, other_project_id = uuid.uuid4(), uuid.uuid4()
    project_socket, other_socket, pending_socket = _Socket(), _Socket(), _Socket()
    subscribed = await manager.connect(
        project_socket, project_id=project_id, user_id=uuid.uuid4()
    )
    manager.activate(subscribed)
    await manager.connect(pending_socket, project_id=project_id, user_id=uuid.uuid4())
    await manager.connect(
        other_socket, project_id=other_project_id, user_id=uuid.uuid4()
    )

    event = _event(project_id)
    await manager.broadcast(event)
    await asyncio.wait_for(project_socket.send_started.wait(), timeout=1)
    await asyncio.sleep(0)

    assert project_socket.sent == [event.model_dump(mode="json")]
    assert other_socket.sent == []
    assert pending_socket.sent == []
    await manager.close_all()


@pytest.mark.asyncio
async def test_connection_and_message_metrics_are_updated_without_labels():
    manager = WebSocketConnectionManager()
    project_id = uuid.uuid4()
    socket = _Socket()
    gauge_before = REGISTRY.get_sample_value("ws_connections") or 0
    sent_before = REGISTRY.get_sample_value("ws_messages_sent_total") or 0
    connection = await manager.connect(
        socket, project_id=project_id, user_id=uuid.uuid4()
    )
    manager.activate(connection)

    assert REGISTRY.get_sample_value("ws_connections") == gauge_before + 1
    await manager.send(connection, {"type": "ping"})
    assert REGISTRY.get_sample_value("ws_messages_sent_total") == sent_before + 1

    await manager.disconnect(connection)
    assert REGISTRY.get_sample_value("ws_connections") == gauge_before
    metric = next(
        collected
        for collected in REGISTRY.collect()
        if collected.name == "ws_connections"
    )
    assert all(not sample.labels for sample in metric.samples)


@pytest.mark.asyncio
async def test_full_outbound_queue_closes_slow_client_and_cleans_up():
    manager = WebSocketConnectionManager(queue_size=1)
    project_id = uuid.uuid4()
    socket = _Socket(block_sends=True)
    dropped_before = REGISTRY.get_sample_value("ws_messages_dropped_total") or 0
    connection = await manager.connect(
        socket, project_id=project_id, user_id=uuid.uuid4()
    )
    manager.activate(connection)

    await manager.broadcast(_event(project_id))
    await asyncio.wait_for(socket.send_started.wait(), timeout=1)
    await manager.broadcast(_event(project_id))
    await manager.broadcast(_event(project_id))

    assert connection.closed
    assert socket.close_code == CLIENT_TOO_SLOW_CLOSE_CODE
    assert project_id not in manager._connections
    assert REGISTRY.get_sample_value("ws_messages_dropped_total") > dropped_before


class _PubSub:
    def __init__(self, event: TaskEvent):
        self.event = event
        self.subscribed_to: str | None = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def subscribe(self, channel: str):
        self.subscribed_to = channel

    async def listen(self):
        yield {"type": "message", "data": "invalid"}
        yield {"type": "message", "data": self.event.model_dump_json()}
        await asyncio.Future()


class _Redis:
    def __init__(self, pubsub: _PubSub):
        self._pubsub = pubsub

    def pubsub(self):
        return self._pubsub


@pytest.mark.asyncio
async def test_process_fanout_subscribes_once_and_dispatches_validated_events(caplog):
    project_id = uuid.uuid4()
    event = _event(project_id)
    pubsub = _PubSub(event)
    socket = _Socket()
    manager = WebSocketConnectionManager()
    connection = await manager.connect(
        socket, project_id=project_id, user_id=uuid.uuid4()
    )
    manager.activate(connection)
    consumer = RedisTaskEventFanout(_Redis(pubsub), manager)
    task = asyncio.create_task(consumer.run())

    try:
        await asyncio.wait_for(socket.send_started.wait(), timeout=1)
        await asyncio.sleep(0)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await manager.close_all()

    assert pubsub.subscribed_to == TASK_EVENTS_CHANNEL
    assert socket.sent == [event.model_dump(mode="json")]
    assert "dropping invalid task event from Redis" in caplog.text
