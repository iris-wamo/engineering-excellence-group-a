# Demo 07: Assignment notification as a retrying Celery job (S5-09)

Design, measurements and limitations: [`docs/s5-09-assignment-notification.md`](../../docs/s5-09-assignment-notification.md).
Everything below was run locally. The captured output is in [`evidence/`](evidence/).

## Setup

```bash
docker compose up -d postgres redis mongodb
make migrate                       # applies e5c3f8a1d920 (notification.assignment_history_id + UNIQUE)
make run                           # terminal 1: API on :8000
make celery-worker                 # terminal 2: worker
```

`scripts/demo_assignment_notification.py` (`make demo-notification MODE=…`) seeds a
project, calls the real API, and reads Postgres and the broker queue (`LLEN celery` on
Redis DB 1).

## 0. Before: notification inside the transaction

`evidence/01-before-inline-notification.txt` (old code, commit `6bb5e7a`):

- The response embedded a `notification` object written in the same transaction.
- `simulate_failure_step=5` (notification) returned **500** and the assignment was
  **rolled back**: the assignee was unchanged and there was no new history row.

## 1. API returns fast, worker processes the job

```bash
make demo-notification MODE=assign COUNT=3   # add WAIT=1 to wait for the worker
```

`evidence/02-after-fast-api-worker-processes.txt`:

```
POST /tasks/1c68…/assign -> 200 in 16.2 ms  notification_queued=True  'notification' in body=False
+0.6s notification for history 682d45bf…: "You have been assigned to task 'Demo task 1 …' by Demo Lead …"
worker: attempt 1/6 -> created (notification_id=…) succeeded in 0.073s
```

New response shape: `evidence/02a-after-response-shape.txt`. It contains
`notification_queued`, has no `notification` object, and `simulate_failure_step=5` now returns 422.

## 2. Duplicate delivery creates no second notification

```bash
make demo-notification MODE=redeliver    # sends the same jobs again to the real worker
```

`evidence/03-after-duplicate-delivery.txt`: every re-sent job returns
`{'status': 'duplicate', …}`, and the row count is `before=3 after=3`.

## 3. A retry (reproducible with the env flag)

```bash
# stop the normal worker, then:
make celery-worker-flaky FAIL_N=2
make demo-notification MODE=assign COUNT=1 WAIT=1
```

`evidence/04-after-retry-then-success.txt`:

```
attempt 1/6  simulated transient failure -> will retry   Retry in 1s
attempt 2/6  simulated transient failure -> will retry   Retry in 0s   (jitter)
attempt 3/6  created                                     {'status': 'created', 'attempts': 3}
```

With `FAIL_N=10` the job gives up after `max_retries=5`: 6 attempts with growing
jittered delays (1, 0, 4, 2, 16 s), then `FAILURE`, and no row is written
(`evidence/05-after-retries-exhausted.txt`).

## 4. Worker stopped → jobs queue → restart → jobs run

```bash
# stop the worker (Ctrl-C), then:
DELETE_LAST=1 make demo-notification MODE=assign COUNT=5   # last task is deleted right after assigning
make demo-notification MODE=queue                          # -> 5
make celery-worker                                         # restart
make demo-notification MODE=wait
```

`evidence/06-after-worker-down-queue-restart.txt`:

```
5 x POST …/assign -> 200 in 12–36 ms, notification_queued=True
queue depth after: 5      (3 s later, still 5: nothing is lost while the worker is down)
worker ready -> 4 x "created", 1 x "permanent failure, not retrying: … not found (task or user deleted)"
4/4 notifications written; queue depth 0; notifications for deleted task: 0
```

The deleted task shows the permanent-error path on a real worker. It is logged once
and not retried.

## 5. Extra: broker (Redis) down

`evidence/07-after-broker-down.txt`: with the Redis container stopped, every
assignment still returned **200** and was saved, with `notification_queued=False`, in
about 0.55–0.6 s because of the enqueue timeout cap. The API logged
`… NOT queued: TimeoutError()`. After Redis came back, the next request was 17 ms
again. All 4 "not queued" jobs were still delivered by Celery's background publish
retry.

`evidence/08-backlog-drain.txt`: 1,100 queued jobs drained in about 31 s with
`--concurrency=2`, all `created` and none failed.

## 6. Response time before vs after

`evidence/09-latency-before-after.txt`: interleaved A/B of old and new code.
p50 was 11.5 ms before and 12.7 ms after, which is within the noise. The win is not
raw speed but that notification work and failures are no longer in the request
(see the doc, §4).

## 7. Tests

```bash
make quality      # ruff + format + mypy + pytest
```

315 passed (`evidence/10-tests-before.txt` shows 297 before the change).
