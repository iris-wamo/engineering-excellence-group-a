"""Dead-letter list for Celery jobs that will not succeed on their own.

A job lands here when it used up all its retries (e.g. the database was down
for longer than the backoff) or failed permanently (e.g. its task was
deleted). Before this, such a job was only logged and then gone; now it is
kept, can be inspected, and can be re-queued once the cause is fixed.

Storage: a capped Redis list in the app database (``REDIS_URL``), newest
first. Redis runs with AOF persistence in compose, so entries survive a
restart. No SQL table on purpose: recording a failure must still work when
the failure *is* the database.

CLI::

    python -m app.worker.dead_letter list [--limit N]
    python -m app.worker.dead_letter replay [--count N]
    python -m app.worker.dead_letter purge
"""

from __future__ import annotations

import argparse
import logging
from datetime import UTC, datetime
from typing import Any, cast

from celery import Celery, Task
from pydantic import BaseModel, Field, ValidationError
from redis import Redis
from redis.exceptions import RedisError

from app.core.config import settings

logger = logging.getLogger("taskflow.worker.dead_letter")

DEAD_LETTER_KEY = "taskflow:dlq:jobs"
# Oldest entries are dropped past this, so a failure storm cannot fill Redis.
DEAD_LETTER_MAX_ENTRIES = 10_000


class DeadLetter(BaseModel):
    """One failed job, with everything needed to understand and re-run it."""

    task_id: str
    task_name: str
    task_args: list[Any] = Field(default_factory=list)
    task_kwargs: dict[str, Any] = Field(default_factory=dict)
    reason: str  # "retries_exhausted" | "permanent" | "error"
    error: str
    attempts: int
    failed_at: datetime


def dead_letter_redis_client() -> Redis:
    """Sync client with short timeouts. Patched in tests."""
    return Redis.from_url(
        settings.REDIS_URL,
        decode_responses=True,
        socket_connect_timeout=2,
        socket_timeout=2,
    )


def record_dead_letter(entry: DeadLetter) -> bool:
    """Store a failed job. Never raises: returns False if Redis is unavailable.

    The error is logged either way, so a job is never lost silently.
    """
    logger.error(
        "dead letter: task=%s id=%s reason=%s attempts=%d args=%s error=%s",
        entry.task_name,
        entry.task_id,
        entry.reason,
        entry.attempts,
        entry.task_args,
        entry.error,
    )
    client = dead_letter_redis_client()
    try:
        pipe = client.pipeline(transaction=True)
        pipe.lpush(DEAD_LETTER_KEY, entry.model_dump_json())
        pipe.ltrim(DEAD_LETTER_KEY, 0, DEAD_LETTER_MAX_ENTRIES - 1)
        pipe.execute()
    except (RedisError, OSError) as exc:
        logger.error(
            "dead letter for %s %s NOT stored: %r", entry.task_name, entry.task_id, exc
        )
        return False
    finally:
        client.close()
    return True


def list_dead_letters(client: Redis, limit: int = 50) -> list[DeadLetter]:
    """Newest first. Unreadable entries are skipped and logged."""
    entries: list[DeadLetter] = []
    raw_entries = cast(list[str], client.lrange(DEAD_LETTER_KEY, 0, max(limit, 1) - 1))
    for raw in raw_entries:
        try:
            entries.append(DeadLetter.model_validate_json(raw))
        except ValidationError:
            logger.warning("skipping unreadable dead letter: %.200s", raw)
    return entries


def replay_dead_letters(client: Redis, app: Celery, count: int = 10) -> int:
    """Re-queue the oldest ``count`` jobs. Returns how many were re-queued.

    An entry is removed only after the broker accepted the job, so a broker
    outage during replay leaves the list unchanged. Jobs are idempotent, so
    re-running one that did partly succeed is safe.
    """
    replayed = 0
    for _ in range(count):
        raw = cast(str | None, client.lindex(DEAD_LETTER_KEY, -1))  # oldest
        if raw is None:
            break
        try:
            entry = DeadLetter.model_validate_json(raw)
        except ValidationError:
            logger.warning("dropping unreadable dead letter: %.200s", raw)
            client.lrem(DEAD_LETTER_KEY, -1, raw)
            continue
        app.send_task(entry.task_name, args=entry.task_args, kwargs=entry.task_kwargs)
        client.lrem(DEAD_LETTER_KEY, -1, raw)
        replayed += 1
        logger.info("replayed dead letter %s %s", entry.task_name, entry.task_id)
    return replayed


class DeadLetterTask(Task):
    """Celery base class: a job that finally fails is recorded, not dropped.

    ``on_failure`` runs once, after the last retry (``autoretry_for`` retries
    do not trigger it). Tasks that handle a permanent failure themselves call
    :meth:`dead_letter` and return normally.
    """

    # Errors this task retries; on_failure uses it to tell "gave up after
    # retries" from "unexpected error". Set by the task definition.
    retried_errors: tuple[type[BaseException], ...] = ()

    def on_failure(
        self,
        exc: BaseException,
        task_id: str,
        args: Any,
        kwargs: Any,
        einfo: Any,  # noqa: ARG002 (Celery's signature)
    ) -> None:
        reason = (
            "retries_exhausted" if isinstance(exc, self.retried_errors) else "error"
        )
        self.dead_letter(reason, exc, args=args, kwargs=kwargs, task_id=task_id)

    def dead_letter(
        self,
        reason: str,
        error: BaseException | str,
        *,
        args: Any = None,
        kwargs: Any = None,
        task_id: str | None = None,
    ) -> bool:
        return record_dead_letter(
            DeadLetter(
                task_id=task_id or self.request.id or "unknown",
                task_name=self.name,
                task_args=list(args if args is not None else self.request.args or []),
                task_kwargs=dict(
                    kwargs if kwargs is not None else self.request.kwargs or {}
                ),
                reason=reason,
                error=repr(error) if isinstance(error, BaseException) else error,
                attempts=self.request.retries + 1,
                failed_at=datetime.now(UTC),
            )
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect and replay failed jobs")
    sub = parser.add_subparsers(dest="command", required=True)
    list_cmd = sub.add_parser("list", help="show failed jobs, newest first")
    list_cmd.add_argument("--limit", type=int, default=20)
    replay_cmd = sub.add_parser("replay", help="re-queue the oldest failed jobs")
    replay_cmd.add_argument("--count", type=int, default=10)
    sub.add_parser("purge", help="delete all failed jobs")
    args = parser.parse_args(argv)

    client = dead_letter_redis_client()
    try:
        if args.command == "list":
            total = client.llen(DEAD_LETTER_KEY)
            print(f"{total} failed job(s) in {DEAD_LETTER_KEY}")
            for e in list_dead_letters(client, args.limit):
                print(
                    f"{e.failed_at:%Y-%m-%d %H:%M:%S}  {e.reason:<17} "
                    f"{e.task_name}  args={e.task_args}  attempts={e.attempts}  "
                    f"error={e.error}"
                )
        elif args.command == "replay":
            from app.worker.celery_app import celery_app

            n = replay_dead_letters(client, celery_app, args.count)
            print(f"re-queued {n} job(s)")
        else:
            removed = client.delete(DEAD_LETTER_KEY)
            print("purged" if removed else "nothing to purge")
    finally:
        client.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
