# Celery monitoring with Flower (S5-11)

Flower provides a live view of Celery workers and task events. The Compose service
uses the same Redis broker and result backend as the worker, is published on
`http://localhost:5555`, and requires HTTP basic authentication. It binds to
loopback so the dashboard is not exposed to other machines by default.

## Start the dashboard

Set `FLOWER_BASIC_AUTH` in `.env` to a strong `username:password` pair. Then run:

```bash
make flower
```

This starts the Compose worker, the single Beat scheduler, and Flower. Open
`http://localhost:5555` and sign in with the configured credentials. The dashboard
shows active workers, task state and runtime, retries, and failures. Compose starts
the worker with events enabled, and the Celery app publishes task-sent events so
queued jobs are visible while no worker is available.

To run only the dashboard alongside an already-running stack:

```bash
docker compose up -d flower
```

The service depends on Redis, not the worker, so Flower remains available to display
an offline worker. To stop the monitoring stack, use `Ctrl-C` with `make flower` or
`docker compose stop flower`.

## Inspect retries, failures, Beat runs, and worker recovery

- **Assignment notification success and retries (S5-09):** set
  `NOTIFICATION_FAIL_FIRST_N=2` before starting the worker, then create an assignment
  with `make demo-notification MODE=assign COUNT=1 WAIT=1`. In Flower, inspect the
  task's retry events and eventual success. To demonstrate a terminal failure, use a
  larger value such as `NOTIFICATION_FAIL_FIRST_N=10`; the task finishes in
  `FAILURE` after the configured retries.
- **Beat runs (S5-10):** set a short `UNREAD_REMINDER_INTERVAL_SECONDS` (for example
  `60`) in `.env` before starting Beat. The task list shows each
  `taskflow.send_unread_reminders` run and its result. Beat itself is a scheduler and
  does not execute the reminder work; the worker does.
- **Worker offline and backlog:** keep Flower running, then stop only the worker:

  ```bash
  docker compose stop celery-worker
  make demo-notification MODE=assign COUNT=3
  ```

  Flower shows the worker offline and task-sent events pending. Restart the worker
  and watch the pending tasks run:

  ```bash
  docker compose start celery-worker
  ```

  The broker queue drains as the worker processes the jobs. The assignment demo needs
  the API available; start the complete stack with `make docker-up` in another
  terminal if needed.

## What Flower cannot tell you

- **Business outcomes:** a Celery `SUCCESS` means the task function returned. It does
  not prove an email or push notification reached a person, that a database state is
  correct, or that a reminder was useful. Check application logs, database records,
  and provider delivery receipts for those outcomes.
- **Request correlation:** Flower identifies Celery task IDs and task arguments, not
  the originating HTTP request or the full business workflow. Correlate with
  application logs and domain IDs (for example the assignment-history ID); do not
  treat Flower as request tracing.
- **Durable history:** Flower's live state is not an audit log. Celery result records
  expire according to `result_expires` (one hour here), and Flower's in-memory view
  is not a permanent event store. Persist the history needed for operations or
  compliance separately.

## Loom demos

The relevant Loom recordings are not linked on the source issues yet. Add the actual
recording URLs here when available; issue links are included for tracking:

- S5-09 assignment notification: [issue #45](https://github.com/iris-wamo/engineering-excellence-group-a/issues/45) — Loom URL pending.
- S5-10 unread reminders: [issue #46](https://github.com/iris-wamo/engineering-excellence-group-a/issues/46) — Loom URL pending.
- S5-11 Flower monitoring: [issue #47](https://github.com/iris-wamo/engineering-excellence-group-a/issues/47) — Loom URL pending.
