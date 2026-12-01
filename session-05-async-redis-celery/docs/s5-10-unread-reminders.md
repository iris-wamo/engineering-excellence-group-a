# S5-10: Periodic unread-notification reminders (Celery Beat + Redis lock)

Depends on S5-08 (Celery worker) and S5-09 (notifications from the worker). The demo
runbook and captured evidence are in
[`demos/08-unread-reminders-beat/`](../demos/08-unread-reminders-beat/demo.md).

## 1. What it does

Every `UNREAD_REMINDER_INTERVAL_SECONDS` (hourly by default), Celery Beat enqueues
`taskflow.send_unread_reminders`. A worker runs it:

1. Takes the Redis lock `taskflow:lock:unread_reminders`. If another run holds it, the
   worker logs the skip and stops.
2. Finds users with notifications **unread for longer than**
   `UNREAD_REMINDER_THRESHOLD_SECONDS`.
3. Sends each of those users **one** reminder notification (type `unread_reminder`,
   with `task_id` NULL), at most once per `UNREAD_REMINDER_WINDOW_SECONDS` window.
4. Releases the lock and logs a summary line.

```
celery-beat (exactly 1) ──every interval──► Redis DB 1 (queue) ──► celery-worker (1..N)
                                                                     │
                       SET taskflow:lock:unread_reminders <token> NX EX ttl
                          │ got it                       │ held by another run
                          ▼                              ▼
          scan unread (partial index), per user:    log "event=skipped
          BEGIN; INSERT notification;                reason=lock_held"; return
          INSERT reminder ON CONFLICT DO NOTHING;
          COMMIT (or ROLLBACK on conflict)
                          │
          Lua: DEL key only if value == my token
```

## 2. Worker vs Beat, and why only one Beat runs

| | Worker (`celery worker`) | Beat (`celery beat`) |
|---|---|---|
| Role | Executes jobs from the queue | Decides *when* a periodic job is due and **enqueues** it |
| Does the work? | Yes | No. It only sends a message. |
| How many? | Scale out freely (`--concurrency`, more containers) | **Exactly one** |
| State | None | Last-run times (`--schedule` file) |

Beat instances don't coordinate with each other. **Every** Beat process sends **every**
due entry, so two Beats run every job twice per interval. Evidence
(`evidence/05-two-beats.txt`): with a second Beat running, each minute had two runs at
:04 and :23. The second run was harmless only because the safety nets below caught it
(`sent=0`), and it still doubled the load. In Compose, `celery-beat` is a single,
unscaled service, with a comment that it must not be scaled. Make the same rule part of
any deployment (one replica, or a leader-elected Beat).

The overlap lock and the database idempotency are **safety nets** for the
cases where the one-Beat rule breaks:

- someone accidentally starts a second Beat
- a manual run is triggered while a scheduled one is still going
- a run is slower than the interval

The nets are not a reason to run two Beats.

Beat entries also set `expires=interval`. If the workers are down, stale ticks are
dropped instead of piling up and all running back to back when a worker returns.

## 3. Overlap: the Redis distributed lock

`app/core/locks.py` holds `RedisLock`. It is reusable for any future scheduled job.

| Step | Command | Why |
|---|---|---|
| Acquire | `SET taskflow:lock:<name> <random 128-bit token> NX EX <ttl>` | `NX`: only if free. `EX`: frees itself if the holder crashes. A single command, so it is atomic. |
| Release | Lua: `if GET(key) == token then DEL(key)` | Only the owner can release. GET and DEL in one script, so it is atomic. |

**Why the token and the Lua script.** Suppose run A's lock expires mid-run, run B
acquires it, and then A finishes. A plain `DEL` from A would delete **B's** lock and
let a third run overlap B. With the token check, A's release returns 0 and B's lock
stays. This is tested in `test_expired_holder_cannot_release_the_new_holders_lock`.

**TTL choice.** `UNREAD_REMINDER_LOCK_TTL_SECONDS` must be greater than
`CELERY_TASK_TIME_LIMIT` (the hard kill), and settings refuse to load otherwise. A
live run therefore never loses its lock. The TTL only matters when a run dies without
releasing (killed, crashed); the next run is then blocked for at most `ttl` seconds.

**Failure handling.**

| Situation | Behaviour |
|---|---|
| Lock held by another run | `INFO event=skipped reason=lock_held`, returns `{"status": "skipped"}` |
| Redis unreachable when acquiring | **Fail closed**: `ERROR event=skipped reason=lock_unavailable`, no DB work. The next tick retries. |
| Run raises (DB down) | Lock released in `finally`; the task is marked `FAILURE` |
| Release fails (Redis gone) | `WARNING event=lock_not_released`; the TTL frees the lock |

## 4. Idempotency: one reminder per user per window

The guarantee lives in the **database**, not in an application-level check.

- **Table `notification_reminder`**: `user_id`, `window_start`, `notification_id`,
  `unread_count`, `oldest_unread_at`, `created_at`.
  `UNIQUE (user_id, window_start)` is the idempotency key.
- **Windows** are fixed and epoch-aligned:
  `window_start = floor((now - 1970-01-01) / window) * window`. Every run inside a
  window computes the same key, so a unique constraint can enforce "once per window"
  atomically. A sliding "last 24 h" rule could only be enforced with a racy
  check-then-insert.
- **One short transaction per user**: `INSERT notification` →
  `INSERT notification_reminder … ON CONFLICT (user_id, window_start) DO NOTHING
  RETURNING id` → `COMMIT`. If the claim returns nothing, the transaction is **rolled
  back**, which removes the notification too. A notification and its tracking row
  are always written together or not at all.
- **Concurrent runs**: the second `INSERT … ON CONFLICT` waits on the unique index
  until the first transaction commits, then does nothing. This is tested with 4 runs
  racing on 6 users: exactly 6 reminders and 0 orphan notifications.
- The candidate query also skips users already reminded in the window (`NOT EXISTS`).
  That is an **optimisation only**: repeat runs see `candidates=0` and do no writes.
  Correctness comes from the constraint.
- Reminder notifications are excluded from the "unread" count, so the job never
  reminds people about its own reminders.

Live evidence: after about 16 hours of 60-second ticks with 5-minute windows (including
overlaps, a held lock and two Beats), the database had 923 reminder rows and 923
reminder notifications, with **0 orphan notifications and 0 duplicate (user, window)
pairs**.

## 5. Query efficiency

Candidates are selected with one grouped query per page:

```sql
SELECT recipient_id, count(*), min(created_at) FROM notification n
WHERE is_read = false AND created_at < :cutoff AND created_at >= :now_minus_max_age
  AND type NOT IN ('unread_reminder')
  AND NOT EXISTS (SELECT 1 FROM notification_reminder r
                  WHERE r.user_id = n.recipient_id AND r.window_start = :window_start)
  AND recipient_id > :last_user_id          -- keyset pagination
GROUP BY recipient_id ORDER BY recipient_id LIMIT :batch
```

- **Partial index** `ix_notification_unread_recipient_created (recipient_id, created_at)
  WHERE is_read = false`: read notifications are not indexed at all. In
  `evidence/08-explain-index.txt` the query scans 9,415 index entries out of 54,469
  rows and runs in 2.9 ms. The anti-join uses `uq_notification_reminder_user_window`.
- **`UNREAD_REMINDER_MAX_AGE_SECONDS`** (30 days) bounds the range scan, so the job
  doesn't nag forever about abandoned notifications.
- **Keyset pagination** (`recipient_id > last`) in `UNREAD_REMINDER_BATCH_SIZE` pages
  is stable under concurrent inserts and needs no `OFFSET`.
- **Short transactions**: one read per page, one small write transaction per user. No
  long transaction holds locks across the whole run. If the run hits the soft time
  limit, everything committed so far stays, and the next tick continues
  idempotently.

## 6. Configuration (`.env`)

| Variable | Default | Demo | Meaning |
|---|---|---|---|
| `UNREAD_REMINDER_INTERVAL_SECONDS` | `3600` | `60` | Beat schedule |
| `UNREAD_REMINDER_THRESHOLD_SECONDS` | `86400` | `120` | Unread for **longer than** this → eligible (strictly greater) |
| `UNREAD_REMINDER_WINDOW_SECONDS` | `86400` | `300` | At most one reminder per user per window (≥ 60) |
| `UNREAD_REMINDER_MAX_AGE_SECONDS` | `2592000` | – | Ignore notifications older than this (must be > threshold) |
| `UNREAD_REMINDER_BATCH_SIZE` | `500` | – | Users per query page (1–10,000) |
| `UNREAD_REMINDER_LOCK_TTL_SECONDS` | `300` | `90` | Lock TTL (must be > `CELERY_TASK_TIME_LIMIT`) |

Invalid combinations fail at startup with a clear message (pydantic validators).

The schedule is read when Beat starts, so restart Beat after changing the interval.
The worker reads the other values at the start of each run.

## 7. Logging

Every line is a single `key=value` record that's easy to grep and parse:

```
unread_reminders run_id=d4448e16 event=started key=taskflow:lock:unread_reminders ttl=90s
unread_reminders run_id=d4448e16 event=completed candidates=42 sent=42 duplicates=0 failed=0 batches=1 window_start=2026-12-01T08:40:00 duration_ms=1181.8
unread_reminders run_id=7bc00f02 event=skipped reason=lock_held key=taskflow:lock:unread_reminders
unread_reminders run_id=… event=skipped reason=lock_unavailable key=… error=ConnectionError(…)
unread_reminders event=user_failed user_id=… error=…     (user deleted mid-run; others continue)
```

## 8. Run it

```bash
make migrate                       # f2a7c4d81e35: notification_reminder + partial index
make celery-worker                 # terminal 1
make celery-beat                   # terminal 2: exactly one
# Compose: docker compose up celery-worker celery-beat
```

For the demo, put the demo values from §6 in `.env` (or export them) for **both**
the worker and Beat. Step-by-step instructions are in the demo runbook.

## 9. Tests

`make test` gives **362 passed** (315 before this change). Ruff, `ruff format --check`,
`mypy app` and `alembic check` are clean.

| Area | Tests |
|---|---|
| Right users selected | `test_selects_only_eligible_users`: eligible, all-read, too recent, only reminders, too old, exactly at the cutoff, one second over, mixed |
| Threshold boundaries | `test_threshold_and_max_age_boundaries` (6 cases: 59:59, exactly 1 h → no, 1 h + 1 s → yes, max-age inclusive) |
| No duplicates | `test_second_run_in_same_window_sends_no_duplicates`, `test_claim_conflict_rolls_back_the_notification`, `test_concurrent_runs_still_one_reminder_per_user`, `test_unique_constraint_on_user_and_window` |
| Windows | `test_next_window_reminds_again_and_ignores_previous_reminder`, `test_stops_reminding_once_notifications_are_read`, `test_window_start_is_epoch_aligned` |
| Lock held / overlapping runs | `test_task_skips_when_lock_is_held` (skip is logged, lock not stolen), `test_overlapping_task_runs_only_one_works` (real overlap across 2 threads) |
| Lock ownership | `test_non_owner_cannot_release`, `test_expired_holder_cannot_release_the_new_holders_lock`, `test_tokens_are_unique_per_holder` |
| Lock expiry | `test_lock_expires_and_can_be_reacquired`, `test_expired_lock_lets_the_next_run_proceed` |
| Failures | `test_task_skips_when_redis_is_down`, `test_lock_released_even_when_the_run_fails`, `test_user_deleted_after_scan_is_skipped_not_fatal` |
| Scale | `test_keyset_batches_cover_every_user` (batch size 2, 5 users, 3 pages) |
| Config | Beat schedule from settings plus `expires`; env overrides; validators (TTL vs time limit, max age vs threshold, ranges) |

Test files are `tests/integration/test_unread_reminders.py`,
`tests/unit/test_redis_lock.py`, `tests/unit/test_reminder_settings.py` and
`tests/unit/test_celery_app.py`. They use the real test DB and real Redis, with a
unique lock name per test, so a running dev Beat is never disturbed. Each test runs
at its own random far-past "now", so leftover rows from other tests can't become
candidates and the assertions are exact.

## 10. Notes and limitations

- **Schema/API:** `notification.task_id` is now nullable (reminders belong to a user,
  not a task), and `NotificationResponse.task_id` is `UUID | None`. Reminders are
  stored, but no endpoint lists a user's own notifications yet; a
  `GET /users/me/notifications` endpoint is a natural follow-up. Downgrading the
  migration deletes task-less notifications.
- **Fixed windows:** the gap between two reminders is about one window (± one
  interval), not exactly one window. Fixed windows are what make the DB constraint
  possible.
- **Clocks:** the window is computed from the worker's UTC clock. Small skew between
  workers only moves the boundary by that skew; the per-window key still holds.
- **Fail closed on Redis:** if Redis is down there are no reminders until it recovers.
  That's acceptable for a reminder, and the DB constraint would still prevent duplicates.
