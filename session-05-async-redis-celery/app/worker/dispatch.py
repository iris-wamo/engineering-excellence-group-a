"""Enqueue worker jobs from the API (S5-09).

Call only after the DB transaction committed: the job reads the committed rows,
and a rolled-back assignment must not produce a notification.
"""

from __future__ import annotations

import asyncio
import logging
from uuid import UUID

from app.worker.tasks import send_assignment_notification

logger = logging.getLogger("taskflow.worker.dispatch")

# Publishing to the broker is blocking network I/O, so it runs in a thread.
# If Redis is down, Celery's publish retries plus connect timeouts could hold
# the request for seconds; this caps how long the API waits.
ENQUEUE_TIMEOUT_SECONDS = 0.5


async def enqueue_assignment_notification(assignment_history_id: UUID) -> bool:
    """Queue the notification job. Never raises; returns False if not queued.

    The assignment is already committed, so a broker failure must not turn a
    successful request into an error. The lost job is logged (see the docs:
    a transactional outbox would close this gap).
    """
    try:
        async with asyncio.timeout(ENQUEUE_TIMEOUT_SECONDS):
            await asyncio.to_thread(
                send_assignment_notification.delay, str(assignment_history_id)
            )
    except Exception as exc:
        logger.error(
            "assignment notification %s NOT queued: %r",
            assignment_history_id,
            exc,
        )
        return False
    return True
