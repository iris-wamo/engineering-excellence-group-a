"""Tracing for Celery worker processes.

Set up in ``worker_process_init``, i.e. in each pool process after the fork:
a tracer provider's export thread does not survive a fork, so one created in
the parent would silently drop every span.
"""

from __future__ import annotations

import os
from typing import Any

from celery import signals

from app.core.config import settings
from app.observability.tracing import configure_tracer_provider, instrument_worker

WORKER_SERVICE_NAME = "taskflow-worker"


@signals.worker_process_init.connect(weak=False)
def _init_worker_tracing(**_: Any) -> None:
    if settings.TRACING_EXPORTER == "none":
        return
    # Imported here: the worker engine is created per process, after the fork.
    from app.worker.db import worker_engine

    configure_tracer_provider(
        WORKER_SERVICE_NAME,
        os.environ.get("GIT_SHA", "unknown"),
        settings.TRACING_EXPORTER,
    )
    instrument_worker(worker_engine)
