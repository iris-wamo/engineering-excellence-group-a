# S5-09: Assignment notification as a retrying Celery job

Depends on S5-08 (Celery app and worker). Demo runbook and captured evidence:
[`demos/07-assignment-notification-job/`](../demos/07-assignment-notification-job/demo.md).

## 1. What changed and why

**Before.** `POST /tasks/{id}/assign` wrote 5 rows in one transaction: task update,
assignment history, status history, activity log, and **notification**. Because the
notification was inside the transaction, a notification problem rolled back the whole
assignment:

```
POST /tasks/{id}/assign?simulate_failure=true&simulate_failure_step=5
-> 500 SIMULATED_TRANSACTION_FAILURE
task assignee unchanged, assignment row count unchanged: the assignment was LOST
```

(Full output: `evidence/01-before-inline-notification.txt`.) Any slow notification
work (an email or push provider, for example) would also have added directly to the
API response time.

**After.** The transaction has 4 steps. After the commit, the service queues
`send_assignment_notification` with the assignment-history id. A Celery worker writes
the notification and retries transient failures. A notification problem can no longer
fail, roll back or slow down an assignment.

```
API request                                     Celery worker
-----------                                     -------------
1 task update     ┐
2 assignment hist │ one transaction
3 status hist     │
4 activity log    ┘ COMMIT
publish task event (S5-05)
send_assignment_notification.delay(history_id) ─► Redis DB 1 ─► load history, task, users
200 {"notification_queued": true, ...}                         INSERT … ON CONFLICT DO NOTHING
                                                               retry transient errors (≤5)
```

## 2. API contract change (breaking)

`TaskAssignResponse` no longer contains `notification` (it doesn't exist when the
response is sent). It now has `notification_queued: bool`. Read notifications from
`GET /tasks/{id}/notifications`. `NotificationResponse` gained an optional
`assignment_history_id`. The `simulate_failure_step` query parameter now accepts 1–4,
and 5 returns 422.

`notification_queued=false` means "not confirmed within 0.5 s", **not** "lost". In the
broker-down demo, all 4 jobs reported as not queued were still delivered once Redis came
back, because Celery's publish retry in the abandoned thread succeeded. Idempotency
makes that late delivery safe.

## 3. Design decisions

| Concern | Decision | Where |
|---|---|---|
| Enqueue timing | After `db.commit()`, never before. The job reads committed rows, and a rolled-back assignment queues nothing. A test checks that another connection already sees the history row at enqueue time. | `TaskService.assign_task` |
| Job arguments | Only the assignment-history id, as a string (the broker accepts JSON only). The worker loads current data itself. | `app/worker/dispatch.py` |
| Blocking I/O | `.delay()` is blocking network I/O, so it runs in `asyncio.to_thread`, capped at `ENQUEUE_TIMEOUT_SECONDS = 0.5`. It never raises. | `enqueue_assignment_notification` |
| Retry policy | `autoretry_for=TRANSIENT_ERRORS`, `retry_backoff=True` (1, 2, 4, 8, 16 s), `retry_backoff_max=60`, `retry_jitter=True`, `max_retries=5`. That is 6 attempts, then `FAILURE`. | `app/worker/tasks.py` |
| Transient errors | `TransientNotificationError`, SQLAlchemy `OperationalError` / `InterfaceError` (lost connection), `OSError` (`ConnectionError`, `TimeoutError`). | `TRANSIENT_ERRORS` |
| Permanent errors | History row, task, assignee or assigner missing (deleting a task or user cascades to the history row), invalid job arguments (Pydantic), and FK `IntegrityError` (row deleted mid-insert). These are logged at ERROR and the job **returns** `{"status": "skipped", ...}`, so it is not retried and not counted as a failure. | `notification_service.py` |
| Idempotency | New column `notification.assignment_history_id` (nullable FK, `ON DELETE CASCADE`) with `UNIQUE` constraint `uq_notification_assignment_history_id`. The insert is `INSERT … ON CONFLICT DO NOTHING RETURNING id`, so the **database** decides, which stays race-safe with 2 workers. A duplicate returns `{"status": "duplicate"}`. | migration `e5c3f8a1d920`, `NotificationRepository.insert_for_assignment_if_absent` |
| Reproducible retries | `NOTIFICATION_FAIL_FIRST_N` (default 0): every job raises `TransientNotificationError` while `self.request.retries < N`. It is stateless, so the same thing happens on every run. | `app/core/config.py` |
| Layering | Delivery logic (`deliver_assignment_notification`) has no Celery dependency and takes a session factory. The worker passes `WorkerSessionLocal` (NullPool, from S5-08), and tests pass a test-DB factory. | `app/services/notification_service.py` |

Why idempotency is required: S5-08 set `task_acks_late=True`, so a worker that dies
after inserting but before acking gets the same message again. Celery is
**at-least-once**, and the unique constraint turns "at least once" into
"exactly one notification".

### Migration

`e5c3f8a1d920` adds the nullable column, the FK and the unique constraint. Existing
notifications keep `NULL`. PostgreSQL treats NULLs as distinct, so they never
conflict; a test covers this. The downgrade drops all three, and up → down → up was
verified. `alembic check` reports no model/migration drift.

## 4. Response time: measured before and after

Method: the old code (commit `6bb5e7a`, run from a git worktree) and the new code ran
side by side against the same Postgres and Redis. There were 5 interleaved rounds of
200 requests each (+20 warm-up) and no worker running. Script:
`scripts/bench_assign_latency.py` (`make bench-assign`). Raw data:
`evidence/latency-raw/`.

| `POST /tasks/{id}/assign` | Before (inline INSERT) | After (enqueue) |
|---|---|---|
| p50 (median of 5 runs) | 11.5 ms | 12.7 ms |
| p95 (median of 5 runs) | 18.3 ms | 19.1 ms |
| mean (median of 5 runs) | 12.3 ms | 13.8 ms |
| p50 range across runs | 9.7–13.2 ms | 10.8–13.5 ms |

**Happy-path latency did not measurably change.** The difference is inside the
run-to-run noise. The removed work was one local INSERT plus a refresh SELECT. The
added work is one Redis publish, which measures `p50 0.88 ms` through `to_thread`
(micro-benchmark, 300 calls). We are not claiming a speed-up that the numbers don't
show.

What did improve is the **worst case and failure behaviour**:

| Situation | Before | After |
|---|---|---|
| Notification step fails | **500**, assignment rolled back and lost | 200, assignment saved, job retried up to 5 times |
| Slow notification work (e.g. a 300 ms email API) | adds 300 ms to every request | not in the request at all |
| Redis/broker down | n/a (no broker) | 200 in ~0.55–0.6 s, `notification_queued=false`, error logged |
| Worker down | n/a | 200 in ~13 ms; jobs wait in Redis and run on restart |

## 5. Tests

All tests run in the normal suite (`make test`): **315 passed**, compared with 297
before this change. `ruff`, `ruff format --check` and `mypy app` are clean.

`tests/integration/test_assignment_notification_job.py` (Celery **eager mode**,
real test DB). These tests are synchronous because the task uses `asyncio.run`, which
can't run inside pytest-asyncio's loop:

| Acceptance criterion | Test |
|---|---|
| success | `test_success_creates_one_notification` |
| retry then success | `test_retry_then_success_with_fail_first_n_flag` (attempts == 3), `test_retries_a_real_transient_db_error` (`OperationalError`) |
| no retry on permanent failure | `test_no_retry_when_task_deleted`, `test_no_retry_when_assignee_deleted`, `test_no_retry_on_invalid_arguments`, `test_fk_race_during_insert_is_permanent`, `test_permanent_failure_is_logged` |
| duplicate delivery → no second notification | `test_duplicate_delivery_creates_no_second_notification`, `test_concurrent_duplicate_deliveries_write_one_row` (5 concurrent), `test_unique_constraint_rejects_second_row_for_same_assignment` |
| retry policy / max retries | `test_task_retry_policy_is_configured`, `test_gives_up_after_max_retries` (6 attempts → FAILURE) |

API and service tests:

- `tests/test_task_assignment.py`: the request queues exactly one job with the right
  id and writes no notification, then running the job writes one. A rollback at steps
  1–4 queues nothing. Broker down gives 200 with `notification_queued=false`. Step 5
  now returns 422. The history row is visible to another connection at enqueue time.
- `tests/unit/test_task_events.py`: call order is `commit → publish → enqueue`, and
  a rollback queues nothing.
- `tests/unit/test_notification_dispatch.py`: sends the id as a string, returns
  `False` and logs when the broker is down, and returns within the timeout when the
  broker hangs.
- `tests/conftest.py`: an autouse fixture records enqueues so API tests never push
  real messages to Redis. Broker queue depth after the full suite: 0.

## 6. Known limitations

- **Dual write (fixed in #84).** Commit and enqueue are two systems, so the job
  used to be lost if the process died between them or the broker stayed down.
  The job is now also written to the transactional outbox in the same
  transaction, and a relay queues it if the request could not; see
  [outbox.md](outbox.md).
- **Exhausted retries.** After 6 attempts the job is `FAILURE` and the notification
  is not written. Since #84 the job is also kept in the dead-letter list (see
  section 7) and can be re-queued once the cause is fixed.
- **Jitter can produce 0 s.** `retry_jitter` picks a random delay in `[0, backoff]`,
  so a log line like `Retry in 0s` is expected and spreads retries out.
- **Reassignment race.** If a task is reassigned before the first job runs, both
  assignees are notified, one per assignment, which matches the history.
- **Hung publishes.** While the broker is down, each timed-out publish keeps one thread
  from the default executor retrying in the background. That is bounded by Celery's
  publish retry policy, but a long outage under heavy load can fill the executor.
  Requests then wait the full 0.5 s cap.

## 7. Dead-letter list (#84)

A job that will not succeed on its own is stored in the Redis list
`taskflow:dlq:jobs` (newest first, capped at 10,000) instead of disappearing:

| Reason | When |
| --- | --- |
| `retries_exhausted` | A transient error (DB or broker down) outlasted all 6 attempts |
| `permanent` | The task, assignee or history row no longer exists, or the job arguments are invalid |
| `error` | An unexpected exception (a bug) |

Each entry keeps the task name, arguments, error, attempt count and time.
Storing it never raises: if Redis is down too, the full entry is still in the
worker's error log. It is Redis, not a SQL table, because the failure being
recorded is often the database itself.

```bash
make dlq-list               # what failed and why
make dlq-replay DLQ_COUNT=10  # re-queue the oldest 10 once the cause is fixed
make dlq-purge              # drop everything (e.g. after a test run)
```

Replay removes an entry only after the broker accepted the job, so it is safe
to run during a broker outage. The job is idempotent, so replaying one whose
notification was in fact written produces `duplicate`, not a second row.

Code: `app/worker/dead_letter.py` (the `DeadLetterTask` base class records the
final failure in `on_failure`). Tests: `tests/unit/test_dead_letter.py` and the
dead-letter assertions in `tests/integration/test_assignment_notification_job.py`.
