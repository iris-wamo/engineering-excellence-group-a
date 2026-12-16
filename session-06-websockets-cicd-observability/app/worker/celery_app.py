"""Celery application: Redis broker (DB 1), Redis result backend (DB 2).

Start a worker with:
    celery -A app.worker.celery_app worker --loglevel=INFO
and the (single) scheduler with:
    celery -A app.worker.celery_app beat --loglevel=INFO
"""

from celery import Celery

import app.observability.celery_metrics
import app.observability.celery_tracing  # noqa: F401
from app.core.config import settings

celery_app = Celery(
    "taskflow",
    broker=settings.CELERY_BROKER_URL,
    backend=settings.CELERY_RESULT_BACKEND,
    include=["app.worker.tasks"],
)

celery_app.conf.update(
    # JSON only: never unpickle broker messages or results.
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    result_accept_content=["json"],
    # Ack after the task finishes so a crashed worker's message is redelivered.
    # Tasks must therefore be idempotent.
    task_acks_late=True,
    # Requeue (instead of failing) when the worker process is killed mid-task.
    task_reject_on_worker_lost=True,
    # Reserve one message per process at a time so long tasks don't hoard work.
    worker_prefetch_multiplier=1,
    # Publish task-sent and worker lifecycle events for Flower's live task view.
    task_send_sent_event=True,
    worker_send_task_events=True,
    # Soft limit raises SoftTimeLimitExceeded for cleanup; hard limit kills the process.
    task_time_limit=settings.CELERY_TASK_TIME_LIMIT,
    task_soft_time_limit=settings.CELERY_TASK_SOFT_TIME_LIMIT,
    result_expires=3600,
    timezone="UTC",
    enable_utc=True,
    broker_connection_retry_on_startup=True,
    # Celery Beat (S5-10). Run exactly ONE beat process: each beat enqueues
    # every entry on its own, so two beats double every run.
    beat_schedule={
        "relay-outbox": {
            "task": "taskflow.relay_outbox",
            "schedule": settings.OUTBOX_RELAY_INTERVAL_SECONDS,
            "options": {"expires": settings.OUTBOX_RELAY_INTERVAL_SECONDS},
        },
        "send-unread-reminders": {
            "task": "taskflow.send_unread_reminders",
            "schedule": settings.UNREAD_REMINDER_INTERVAL_SECONDS,
            # If workers are down, stale ticks expire instead of piling up and
            # all running back to back when a worker returns.
            "options": {"expires": settings.UNREAD_REMINDER_INTERVAL_SECONDS},
        },
    },
)
