# Transactional outbox (#84)

## The problem it solves

Assigning a task or changing its status does two things after the database
commit: it publishes a task event to Redis (for WebSockets and stream
consumers) and, for assignments, queues the notification job on the Celery
broker. Before the outbox these were plain calls after `COMMIT`. If Redis or
the broker was down, or the process died between the commit and the call, the
change was saved but the event or job was **lost**, with only a log line.

## How it works

```
request ──► BEGIN
            task / history / activity-log writes
            INSERT outbox_event (task event)            ◄─ same transaction
            INSERT outbox_event (notification job)      ◄─ (assignments only)
            COMMIT
        ──► publish event / queue job right away (fast path)
        ──► UPDATE outbox_event SET published_at = now()   for what was sent

celery beat, every 10 s ──► taskflow.relay_outbox
            SELECT unsent rows older than 5 s … FOR UPDATE SKIP LOCKED
            send each one; mark sent, or record the failure and retry next run
            DELETE rows sent more than 24 h ago
```

- **The rows commit with the change.** A rolled-back request leaves no outbox
  row, so nothing is sent for a change that didn't happen.
- **Fast path first.** The request still sends immediately, so live updates are
  as quick as before. The relay only handles what the request could not send.
- **The grace period** (`OUTBOX_RELAY_GRACE_SECONDS`, 5 s) keeps the relay off
  rows whose request is still sending them.
- **`SKIP LOCKED`** lets two relay runs overlap without sending the same row
  twice or waiting on each other.
- **One bad row doesn't block the rest.** If sending a row raises, the error is
  recorded on that row (`attempts`, `last_error`) and the batch continues.

## Delivery guarantee: at least once

If a message is sent but marking the row fails (for example the database blips
right after the publish), the relay sends it again. Consumers already handle a
repeat:

- a task event keeps the same `event_id` (the outbox row id) and carries
  `task_revision`, so a consumer can drop an event it has seen or that is older
  than what it has;
- the notification job is idempotent per assignment-history id (a second run
  finds the notification and returns `duplicate`).

## Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `OUTBOX_RELAY_INTERVAL_SECONDS` | 10 | How often Beat runs the relay |
| `OUTBOX_RELAY_GRACE_SECONDS` | 5 | Rows younger than this are left to the request |
| `OUTBOX_RELAY_BATCH_SIZE` | 100 | Rows per relay run |
| `OUTBOX_RETENTION_HOURS` | 24 | Sent rows are deleted after this long |

## Operating it

Unsent backlog (should be at or near 0):

```sql
SELECT topic, count(*), min(created_at) AS oldest, max(attempts) AS max_attempts
FROM outbox_event WHERE published_at IS NULL GROUP BY topic;
```

Why a row keeps failing:

```sql
SELECT id, topic, attempts, last_error, created_at
FROM outbox_event WHERE published_at IS NULL AND attempts > 0
ORDER BY created_at LIMIT 20;
```

Rows with an unknown topic or a malformed payload are kept (not dropped) so
they can be inspected; fix the cause and they are sent on the next run.

## Code and tests

- `app/models/outbox_event.py`, migration `b3f6d2a8c417`
- `app/events/outbox.py`: staging, `mark_sent`, `relay_unsent`
- `app/services/task_service.py`: rows staged inside `transaction(db)`
- `app/worker/tasks.py`: `taskflow.relay_outbox`, scheduled in `app/worker/celery_app.py`
- `tests/integration/test_outbox.py`: rows commit with the change and none on
  rollback; Redis and broker down → the relay sends both later; grace period;
  failure recorded and retried; a raising row doesn't block the batch; unknown
  topic kept; purge; overlapping relays never send the same row
- `tests/unit/test_task_events.py`: staged before the commit, marked only after
  a successful send
