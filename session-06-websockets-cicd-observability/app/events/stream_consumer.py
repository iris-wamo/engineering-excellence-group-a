"""Redis Streams consumer group for task events (at-least-once delivery).

Run with `make stream-consumer`. Each message is acked only after it has been
processed. Messages left pending by a crashed consumer are taken over with
XAUTOCLAIM, and `event_id` dedupe makes redelivery safe.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import socket
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError
from redis.asyncio import Redis
from redis.exceptions import ResponseError

from app.core.config import settings
from app.events.publisher import TASK_EVENTS_STREAM
from app.events.schemas import TaskEvent
from app.observability.structured_logging import configure_logging

logger = logging.getLogger("taskflow.stream_consumer")

GROUP = "notifications"
DEDUPE_KEY = "taskflow:events:processed:{group}:{event_id}"
DEDUPE_TTL_SECONDS = 24 * 60 * 60
CLAIM_MIN_IDLE_MS = 5_000
BLOCK_MS = 2_000
BATCH = 10


class SimulatedCrashError(Exception):
    """Raised by --crash-before-ack to stop the consumer like a crash would."""


@dataclass
class StreamConsumer:
    redis: Redis
    consumer: str
    stream: str = TASK_EVENTS_STREAM
    group: str = GROUP
    claim_min_idle_ms: int = CLAIM_MIN_IDLE_MS
    crash_before_ack: bool = False

    async def ensure_group(self) -> None:
        """Create the group (and the stream) once; safe to call on every start."""
        try:
            await self.redis.xgroup_create(
                self.stream, self.group, id="0", mkstream=True
            )
            logger.info("created group %s on %s", self.group, self.stream)
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    async def handle(self, message_id: str, fields: dict[str, str]) -> None:
        """Process one message, then mark it done and ack it."""
        try:
            event = TaskEvent.model_validate_json(fields.get("event", ""))
        except ValidationError:
            # retrying won't fix a bad payload, so ack it to stop redelivery
            logger.warning("%s: invalid payload, acked and skipped", message_id)
            await self.redis.xack(self.stream, self.group, message_id)
            return

        key = DEDUPE_KEY.format(group=self.group, event_id=event.event_id)
        if await self.redis.exists(key):
            logger.info(
                "%s: duplicate event_id=%s, acked without processing",
                message_id,
                event.event_id,
            )
            await self.redis.xack(self.stream, self.group, message_id)
            return

        self.process(message_id, event)
        await self.redis.set(key, message_id, nx=True, ex=DEDUPE_TTL_SECONDS)

        if self.crash_before_ack:
            raise SimulatedCrashError(message_id)
        await self.redis.xack(self.stream, self.group, message_id)
        logger.info("%s: acked", message_id)

    def process(self, message_id: str, event: TaskEvent) -> None:
        """Stand-in for real work, e.g. sending a notification."""
        data = event.data.model_dump(mode="json", exclude_none=True)
        logger.info(
            "%s: processed %s event_id=%s task=%s data=%s",
            message_id,
            event.type,
            event.event_id,
            event.task_id,
            data,
        )

    async def reclaim(self) -> int:
        """Take over messages another consumer read but never acked."""
        claimed = 0
        start = "0-0"
        while True:
            start, messages, _deleted = await self.redis.xautoclaim(
                self.stream,
                self.group,
                self.consumer,
                min_idle_time=self.claim_min_idle_ms,
                start_id=start,
                count=BATCH,
            )
            for message_id, fields in messages:
                logger.info("%s: reclaimed with XAUTOCLAIM", message_id)
                await self.handle(message_id, fields)
                claimed += 1
            if start == "0-0":
                return claimed

    async def read_new(self) -> int:
        """Read messages never delivered to anyone in the group."""
        response: Any = (
            await self.redis.xreadgroup(
                self.group,
                self.consumer,
                {self.stream: ">"},
                count=BATCH,
                block=BLOCK_MS,
            )
            or []
        )
        handled = 0
        for _stream, messages in response:
            for message_id, fields in messages:
                await self.handle(message_id, fields)
                handled += 1
        return handled

    async def run(self) -> None:
        await self.ensure_group()
        logger.info(
            "consumer %s reading %s as group %s", self.consumer, self.stream, self.group
        )
        while True:
            await self.reclaim()
            await self.read_new()


async def main(crash_before_ack: bool) -> None:
    redis = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    consumer = StreamConsumer(
        redis,
        consumer=os.getenv("CONSUMER", f"{socket.gethostname()}-{os.getpid()}"),
        crash_before_ack=crash_before_ack,
    )
    try:
        await consumer.run()
    finally:
        await redis.aclose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Task events stream consumer")
    parser.add_argument(
        "--crash-before-ack",
        action="store_true",
        help="exit after processing the first message, without acking it",
    )
    args = parser.parse_args()
    configure_logging(service="stream-consumer", level=settings.LOG_LEVEL)
    try:
        asyncio.run(main(args.crash_before_ack))
    except SimulatedCrashError as exc:
        logger.error("crashed before XACK of %s", exc)
        raise SystemExit(1) from None
    except KeyboardInterrupt:
        logger.info("stopped")
