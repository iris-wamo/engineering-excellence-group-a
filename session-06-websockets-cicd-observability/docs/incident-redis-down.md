# Incident: Redis unavailable (S6-09)

Ticket: [#66 S6-09](https://github.com/iris-wamo/engineering-excellence-group-a/issues/66).
Simulated incident, run on 2026-12-14. Evidence:
[`demos/09-redis-incident/evidence/`](../demos/09-redis-incident/evidence/).

## Summary

Redis was made unavailable for two minutes. The API kept answering every
request with `200`, so nothing looked broken from the error-rate side, but
three features failed silently at once:

- **Real-time updates stopped.** 34 of 34 status changes made during the
  outage never reached the WebSocket client watching the project.
- **Assignment notifications were lost.** 34 of 34 assignments returned
  `notification_queued: false`; the Celery job was never queued and nothing
  retries it later.
- **The task summary got slower.** p50 went from 7.8 ms (cache hit) to 316 ms
  (computed every time), 40x slower; with Redis frozen instead of stopped it
  was 1.3 s.

`/health/ready` reported `redis` as failing within 3 s, which is the signal
the `TaskflowApiNotReady` alert is built on. Restarting Redis restored
everything without restarting the API or the worker: readiness at once,
WebSocket delivery after 7 s, the worker after 10 s.

## Scenario and how to reproduce

Redis was chosen because the app uses it for three unrelated things: the
summary cache (DB 0), task events over Pub/Sub and Streams for WebSocket
fan-out (DB 0), and the Celery broker and result backend (DB 1 and 2). One
outage therefore crosses the API, the real-time path and background jobs.

| Command | What it does |
| --- | --- |
| `make incident-redis-down` | `docker compose stop redis` (connections refused) |
| `make incident-redis-down INCIDENT_MODE=pause` | `docker compose pause redis` (Redis frozen: connections hang until timeouts) |
| `make incident-restore` | unpause/start Redis, wait for its healthcheck, print `/health/ready` |
| `make incident-status` | Redis container state and `/health/ready` |
| `make incident-drive` | user actions every 2 s until Ctrl-C (use beside the two commands above) |
| `make incident-run` | the whole run: 60 s baseline, fault, 120 s outage, restore, 60 s recovery; writes `timeline.jsonl` and `summary.json` |

`scripts/incident_drive.py` seeds a project with a manager and a member, keeps
a WebSocket subscribed to the project (like a teammate's open board), and
every 2 seconds:

1. reads `GET /tasks/summary` twice and times the second read (`X-Cache`),
2. moves a fresh task to `in_progress` and waits up to 2 s for its event on
   the WebSocket,
3. assigns the task to the member and reads `notification_queued`,
4. reads `GET /health/ready`.

It also scrapes the API and worker `/metrics` at each phase boundary.

Setup used for the evidence: API (`TRACING_EXPORTER=console`), one Celery
worker (prefork, 2 processes, metrics on `:9808`), PostgreSQL 16 and Redis 7,
run as local processes with the same code and settings as `compose.yaml`; the
fault was `redis-cli shutdown` / `redis-server` (same effect as
`docker compose stop|start redis`) and `SIGSTOP` / `SIGCONT` for the pause
variant (same effect as `docker compose pause|unpause`). Dashboard, Prometheus
alert and Jaeger screenshots are taken from the compose stack
(`make obs-up`) during the demo and stored in
`demos/09-redis-incident/screenshots/`.

## Timeline (UTC, main run: Redis stopped)

| Time | Event |
| --- | --- |
| 09:56:43 | Baseline starts: 30 actions, all healthy (see below) |
| **09:57:43.7** | **Fault injected: Redis stopped** |
| 09:57:43.7 | Worker: `Connection to broker lost. Trying to re-establish the connection...`; API: WebSocket fan-out subscriber disconnected |
| 09:57:43.8 | First tick of the outage: `/health/ready` → `503`, `failing: ["redis"]` |
| 09:57:44.4 | First status change returns `200` but logs `event task.status_changed ... not published: ConnectionError` |
| 09:57:47.0 | First assignment returns `200` with `notification_queued: false`; log `assignment notification ... NOT queued` |
| 09:57:49.7 | API starts logging `celery.backends.redis Connection to Redis lost: Retry (n/20)` (591 lines in 2 minutes) |
| 09:58:08.7 | API logs `CRITICAL Retry limit exceeded while trying to reconnect to the Celery result store backend` |
| 09:58:43 – 09:59:13 | `TaskflowApiNotReady` would fire (detection, see below) |
| **09:59:45.3** | **Mitigation: Redis started**; next tick: readiness `200`, summary `HIT`, `notification_queued: true` |
| 09:59:52.1 | WebSocket fan-out subscriber reconnected (`redis task event subscriber ready`) |
| 09:59:52.5 | First status change delivered over WebSocket again (7.1 s after restore) |
| 09:59:55.8 | Worker reconnected to the broker; 09:59:56.9 first notification job succeeds |
| 10:00:44 | Recovery phase ends: 30/30 actions healthy, 27/30 events delivered (the 3 misses are the first 7 s) |

## Symptoms and user impact

| Signal per phase | Baseline (30 ticks) | Outage, Redis stopped (34 ticks) | Recovery (30 ticks) |
| --- | --- | --- | --- |
| Status change returns 200 | 30 | **34** | 30 |
| Status change delivered over WebSocket | 30 (p50 16.5 ms) | **0** | 27 |
| Assignment returns 200 | 30 | **34** | 30 |
| `notification_queued: true` | 30 | **0** | 30 |
| Assign latency p50 | 27 ms | **538 ms** (0.5 s enqueue timeout) | 27 ms |
| Summary served from cache | 30 | **0** | 30 |
| Summary latency p50 | 7.8 ms | **316 ms** | 7.5 ms |
| `/health/ready` = 200 | 30 | **0** (`failing: ["redis"]`) | 30 |
| `ws_messages_sent_total` increase | 60 | **0** | 55 |
| `celery_task_succeeded_total` (notification job) increase | 30 | **0** | 35 |
| API 5xx responses (excluding `/health/ready`) | 0 | **0** | 0 |

Variant, Redis **paused** (hangs instead of refusing; 12 ticks in 120 s):

| Signal | Outage |
| --- | --- |
| Status change | 200, p50 **1525 ms** (1 s publish timeout + 0.5 s cache invalidation timeout) |
| Assignment | 200, p50 **2034 ms**, `notification_queued: false` 12/12 |
| Summary | p50 **1317 ms** |
| WebSocket delivery | 0/12 |
| `/health/ready` | 503 (2 s Redis deadline) |

User impact during the two minutes:

- **Teammates' boards went stale.** The WebSocket stayed open (0 reconnects),
  so the client had no reason to resync: changes made by others simply did
  not appear until the next event or a page reload.
- **Assignees were never told.** 34 notifications are gone for good: the
  assignment is committed, the job was never queued and nothing replays it.
- **The summary was slower but correct.** It fell back to the database on
  every request.
- **Nobody saw an error.** Every user action succeeded, so users would not
  report it quickly. This is the main reason detection must not rely on
  error rate.

## Diagnosis: telling symptoms from the root cause

The symptoms point at three different features; four signals show they have
one cause.

1. **Readiness (root cause directly).** `GET /health/ready` returned
   `503 {"checks": {"postgres": "ok", "redis": "unavailable"}, "failing": ["redis"]}`
   from the first tick, and the log line `readiness check failed` carries
   `dependency: "redis"`. Postgres stayed `ok`, which rules out the database.
2. **Metrics (symptom, and its scope).** `http_requests_total` for
   `PATCH /tasks/{task_id}/status` kept rising with `status_class="2xx"`
   (34 during the outage) while `ws_messages_sent_total` stayed flat at 0,
   and `celery_task_succeeded_total` for the notification job stopped. So
   requests are fine and the loss is after the request, on the Redis side.
   On the dashboard: *Request rate* flat, *Error rate* 0, *Live WebSocket
   connections* unchanged, *WebSocket messages sent* drops to 0, *Celery
   throughput* drops to 0, *API instances ready* drops to 0.
3. **Traces (where exactly).** The trace of a status change during the
   outage (`evidence/redis-stop/trace-excerpt.txt`): HTTP 200 in 20 ms, all
   PostgreSQL spans fine, but the `XADD` span is `ERROR` with
   `redis.exceptions.ConnectionError: Error 111 connecting to localhost:6379`,
   the `PUBLISH` span is missing (never reached) and the cache `DEL` is
   `ERROR` too. In the pause variant the same trace takes 1520 ms, of which
   `XADD` 1001 ms and `DEL` 501 ms: the latency is Redis timeouts, not the DB.
4. **Logs (which features).** With `trace_id` and `request_id` on every line,
   one request shows `event task.status_changed ... not published` (real-time
   path), assignments show `assignment notification ... NOT queued` (Celery
   path), every summary shows `summary cache: Redis unavailable` (cache path),
   and the worker logs `Cannot connect to redis://...:6379/1` (broker).

Cause hypothesis: Redis was unreachable (process stopped), so every Redis
client in the system failed at once. The API degraded as designed (no 5xx)
but its degradations are silent. Confirmed by the fault injection itself, by
readiness naming `redis` alone, and by full recovery after starting Redis
with no other change.

## Mitigation and verification

Mitigation: start Redis (`make incident-restore`). No restart of the API or
worker was needed:

- readiness `200` on the first tick after the restart,
- summary back to cache hits (7.5 ms p50),
- `notification_queued: true` again, and the worker reconnected in 10 s and
  processed the queued jobs,
- WebSocket delivery back after 7.1 s: the fan-out subscriber retries with
  exponential backoff (1, 2, 4, 8, 10 s), so it can take up to 10 s.

Verified by the recovery phase of the driver: 30/30 healthy ticks except the
first 3 WebSocket deliveries.

Not recovered: the 34 lost notifications and the 34 + 34 lost task events
(status and assignment). WebSocket clients do not resync because their socket
never closed.

## Detection time against the S6-08 alerts

| Alert (S6-08) | Fired? | Why |
| --- | --- | --- |
| `TaskflowApiNotReady` (`probe_success == 0` for 1m) | **Yes, 60–90 s after the fault** | readiness fails on the first probe; Prometheus probes every 15 s, needs 1 minute of failures and evaluates every 15 s: 0–15 s + 60 s + 0–15 s |
| `TaskflowApiHighErrorRate` (5xx > 5%) | No | no 5xx; `/health/ready` is excluded from the rule |
| `TaskflowApiHighLatency` (p95 > 1 s for 10m) | No | stopped: below 1 s. Paused: above 1 s, but the outage was shorter than 10 minutes |
| `TaskflowTaskReadSlo*` | No | `GET /tasks/{task_id}` does not use Redis |
| `TaskflowWorkerDown` (`up == 0`) | No | the worker process and its `:9808/metrics` stay up although it cannot reach the broker |
| `TaskflowCeleryTaskFailures` / `RetrySpike` | No | jobs never reach the broker, so they neither fail nor retry |

Measured: the symptom was visible on readiness 0.1 s after the fault (first
driver tick) and in logs within 1 s. Alerting: **one critical alert, 60–90 s
after the fault**. That is the only page an on-call engineer would get.

## Review

**Which alert should have fired.** `TaskflowApiNotReady` did, and it is the
right alert for the root cause. What was missing is an alert on the user
impact: "task events are not being published" and "notifications are not
being queued". Both failures were only in logs. A longer, partial Redis
problem (one API instance, or intermittent timeouts) could keep readiness
mostly green while still dropping events and notifications.

**What was noisy.**
- In two minutes the API wrote 1,002 log lines at WARNING or above. 617 of
  them (62 %) came from Celery's result backend: 591
  `Connection to Redis lost: Retry (n/20)` and 26 `CRITICAL ... The Celery
  application must be restarted`. Another 203 were `summary cache` warnings
  (several per summary request). The 134 lines that explain the impact
  in this window
  (`not published`, `NOT queued`, `readiness check failed`) were 13 %.
- The CRITICAL message is misleading: the API recovered without a restart
  because it never reads task results.

**What was missing or misleading.**
- No metric for lost events or lost notifications.
- `TaskflowWorkerDown` only checks that the metrics endpoint answers, not that
  the worker can reach the broker. (The compose healthcheck from S6-08,
  `celery inspect ping`, does go through the broker and would show the worker
  `unhealthy` in `docker compose ps`.)
- In the pause variant, `notification_queued: false` was wrong for 6 of the
  12 assignments: the publish kept running in its thread after the 0.5 s
  timeout and was delivered when Redis resumed.

**Preventive actions** (in order of value):

| # | Change | Effect on a repeat |
| --- | --- | --- |
| 1 | Counters `taskflow_task_events_publish_failed_total` and `taskflow_notifications_enqueue_failed_total` (increment where the code already logs), plus an alert `increase(...[5m]) > 0`, warning, no `for` | user-impact alert within one scrape (15–30 s) instead of 60–90 s, and it also catches partial outages |
| 2 | **Done in #84.** Transactional outbox for notifications and task events: write them in the same DB transaction, a relay publishes to Redis ([outbox.md](outbox.md)) | an outage delays notifications and events instead of losing them |
| 3 | Fire-and-forget tasks (`ignore_result=True`, or no result backend in the API) | removes the 591-line retry storm and the false CRITICAL |
| 4 | Rate-limit the per-request Redis warnings (one line per dependency per 30 s with a count) | the important lines stay readable |
| 5 | Worker broker metric (`celery_worker_broker_connected` gauge from the consumer's connection events) and alert on it | `TaskflowWorkerDown` covers "alive but cut off" |
| 6 | Short circuit breaker around Redis in the request path after the first failure | the paused case stops adding 1.5–2 s to every write |
| 7 | Redis with persistence and a replica (Sentinel or a managed service) | fewer outages in the first place |
| 8 | WebSocket clients resync (S6-06) on a server "degraded" message, or the server closes sockets when the fan-out subscriber is down | stale boards repair themselves |

### Since this incident: the transactional outbox (#84)

The runs above were recorded before #84. With the outbox, a status change or
assignment during a Redis outage still commits and still answers 200, and its
task event and notification job are saved in `outbox_event` in the same
transaction. When Redis is back, the Beat relay (every 10 s) sends them, so they
arrive late instead of never.

Measured with the same script after #84 (`evidence/redis-stop-with-outbox/`,
baseline 20 s, Redis stopped 30 s, recovery 45 s):

| | Before #84 (`redis-stop`) | With the outbox |
| --- | --- | --- |
| Outage actions answered 200 | 34 + 34 | 9 + 9 |
| Delivered live during the outage | 0 | 0 (Pub/Sub needs Redis) |
| Notifications that never arrived | 34 | **0**: 32 sent during recovery = 23 new + 9 held |
| Task events that never reached WebSocket clients | 68 | **0**: 64 sent during recovery = 46 new + 18 held |
| Relay after Redis returned | – | `outbox relay sent=27 failed=0` (9 notifications + 18 events) |

`notification_queued` in the assign response is still `false` during the
outage; it now means "not queued yet", not "lost". Details:
[outbox.md](outbox.md).

## Evidence

| File | Contents |
| --- | --- |
| `evidence/redis-stop/summary.json` | per-phase counts, latency, recovery times, detection window, metric deltas |
| `evidence/redis-stop/timeline.jsonl` | every tick: summary/status/assign results, WebSocket delivery, readiness, `request_id` |
| `evidence/redis-stop/api-log-excerpt.txt` | log counts in the outage window and one line per signal (JSON, with `request_id` / `trace_id`) |
| `evidence/redis-stop/worker-log-excerpt.txt` | broker lost, reconnect, first job after recovery |
| `evidence/redis-stop/trace-excerpt.txt` | the same request traced before and during the outage |
| `evidence/redis-pause/*` | the same for the pause variant |
| `evidence/redis-stop-with-outbox/*` | a shorter stop run after #84: summary, timeline and the relay line that sent the held rows |
| `screenshots/` | dashboard before/during/after, Prometheus alert firing, Jaeger trace (added from the compose run) |
