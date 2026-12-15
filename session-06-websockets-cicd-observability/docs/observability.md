# Observability: logs, metrics, traces, dashboard and SLOs (S6-07, S6-08)

Ticket: [#64 S6-07](https://github.com/iris-wamo/engineering-excellence-group-a/issues/64).
Builds on `RequestIDMiddleware` from `taskflow_shared.logging` and on the
WebSocket gauges added in S6-05.

| Piece | Where |
| --- | --- |
| JSON formatter, log context, redaction | `app/observability/structured_logging.py` |
| HTTP metrics + one log line per request | `app/observability/http.py` (`ObservabilityMiddleware`) |
| API scrape endpoint `GET /metrics` | `app/api/v1/routes/metrics.py` |
| Celery metrics, task logs, worker endpoint | `app/observability/celery_metrics.py` (signals) |
| WebSocket gauges/counters (S6-05) | `app/observability/metrics.py` |

## Structured logs

The API (`service: "api"`) and the worker (`service: "worker"`) write one JSON
object per line to stdout. Uvicorn's and Celery's own loggers go through the
same handler, so there is a single format to search. The Redis consumers
(`make pubsub-consumer`, `make stream-consumer`) use the same JSON format, and
no `taskflow.*` logger has a handler of its own, so nothing is printed twice
(`tests/unit/test_logging_json_only.py`).

```json
{"timestamp": "2026-12-13T20:19:02.692Z", "level": "INFO", "logger": "taskflow.http",
 "service": "api", "message": "GET /tasks/{task_id} -> 200",
 "request_id": "cd24e9f91d6e413aad9f7c108e8593bb", "event": "http_request",
 "operation": "GET /tasks/{task_id}", "outcome": "success", "duration_ms": 8.41,
 "http_method": "GET", "http_route": "/tasks/{task_id}", "status_code": 200,
 "user_id": "6f0c…", "task_id": "3fa85f64-…"}
```

| Field | Present | Meaning |
| --- | --- | --- |
| `timestamp` | always | UTC, ISO 8601, milliseconds |
| `level`, `logger`, `service`, `message` | always | |
| `request_id` | always (`null` outside a request) | `X-Request-ID` of the HTTP request. Worker logs carry the ID of the API request that enqueued the job (copied into the message headers on publish). |
| `user_id` | authenticated requests | set by `get_current_user` |
| `project_id`, `task_id` | when the route has them | from the path parameters |
| `operation` | event lines | `"<METHOD> <route template>"` or the Celery task name |
| `outcome` | event lines | HTTP: `success`, `client_error`, `server_error`. Celery: `success`, `failure`, `retry` |
| `duration_ms` | event lines | handler or task run time |
| `error_category` | failed event lines | fixed vocabulary for HTTP (`unauthenticated`, `forbidden`, `not_found`, `conflict`, `validation`, `server_error`, `unhandled_exception`, …); the exception class name for Celery (`TransientNotificationError`) |
| `celery_task_id`, `celery_task_name`, `attempt` | worker | every log line written while a task runs |

Event lines are `event: "http_request"` (one per HTTP request) and
`event: "celery_task"` (one per task run). Successful `/metrics` and health
probe requests are logged at `DEBUG` so scrapes do not flood the log; they are
still counted. Uvicorn's access log is set to `WARNING` because the request
line above replaces it.

`LOG_LEVEL` (default `INFO`) sets the level for the API; the worker uses its
`--loglevel`.

### Redaction

The formatter redacts every record, from any logger:

- fields whose **name** contains `password`, `token`, `secret`,
  `authorization`, `cookie`, `api_key`, `credential`, `private_key` or `jwt`
  become `[REDACTED]`, at any depth inside dicts and lists;
- inside **text** (messages, exception text, string values):
  `Bearer <token>`, JWT-shaped strings, `?token=` / `&access_token=` query
  parameters and `password=…` / `"secret": "…"` / `Authorization: …` pairs.

The middleware never logs request bodies, query strings or headers.
Celery's own "received" and trace logs normally include task arguments and
return values; those are replaced with `[omitted]`. Tests:
`tests/unit/test_structured_logging.py::test_redacts_passwords_tokens_headers_and_payloads`,
`tests/unit/test_http_observability.py::test_request_logs_never_contain_credentials_or_bodies`
and `tests/unit/test_celery_observability.py::test_celery_trace_logs_drop_task_arguments_and_results`.

## Metrics

### API: `GET /metrics`

Hidden from the OpenAPI schema. Open by default (counters and buckets only,
no identifiers), so local development needs no setup. Set `METRICS_TOKEN` to
require `Authorization: Bearer <METRICS_TOKEN>`; the token is compared with
`secrets.compare_digest` and a missing or wrong token gets `401`. Prometheus
then needs the same token in its scrape config:

```yaml
  - job_name: taskflow-api
    authorization:
      type: Bearer
      credentials_file: /etc/prometheus/metrics_token
```

One registry per API process: with several Uvicorn workers or replicas,
scrape each instance (Prometheus adds an `instance` label).

| Metric | Type | Labels |
| --- | --- | --- |
| `http_requests_total` | counter | `method`, `route`, `status_class` |
| `http_request_duration_seconds` | histogram (5 ms … 10 s) | `method`, `route`, `status_class` |
| `ws_connections` | gauge | – (S6-05) |
| `ws_messages_sent_total`, `ws_messages_dropped_total` | counter | – (S6-05) |

Useful queries:

```promql
# request rate per route
sum by (route) (rate(http_requests_total[5m]))
# error rate (share of 5xx)
sum(rate(http_requests_total{status_class="5xx"}[5m]))
  / sum(rate(http_requests_total[5m]))
# p95 latency per route
histogram_quantile(0.95,
  sum by (le, route) (rate(http_request_duration_seconds_bucket[5m])))
```

### Celery worker: `:9808/metrics`

| Metric | Type | Labels |
| --- | --- | --- |
| `celery_task_succeeded_total` | counter | `task_name` |
| `celery_task_failed_total` | counter | `task_name` |
| `celery_task_retried_total` | counter | `task_name` |
| `celery_task_duration_seconds` | histogram (10 ms … 60 s) | `task_name`, `outcome` |

They are recorded from Celery signals (`task_prerun`, `task_postrun`,
`task_success`, `task_failure`, `task_retry`), so task code is unchanged. A
retry counts once in `retried` and the later attempt counts in `succeeded` or
`failed`. A task that returns normally is a success even when its result says
`skipped`.

**How to scrape it.** The worker's main process starts an HTTP server on
`CELERY_METRICS_PORT` (default `9808`, `0` disables it) when it is ready. The
default prefork pool runs tasks in child processes, so the counters live in
several processes: with `PROMETHEUS_MULTIPROC_DIR` set, each child writes its
samples to that directory and the endpoint returns their sum.

```bash
# Docker Compose (already configured: tmpfs dir, port published on localhost)
docker compose up --build celery-worker
make worker-metrics            # curl localhost:9808/metrics

# Local worker (Makefile empties the directory and sets both variables)
make celery-worker
make worker-metrics
```

Prometheus scrapes both endpoints with `monitoring/prometheus/prometheus.yml`
(see [Dashboard](#dashboard-prometheus-and-grafana)).

Without `PROMETHEUS_MULTIPROC_DIR`, only a `--pool=solo` or `--pool=threads`
worker reports task metrics correctly. The directory must start empty for
each worker run (compose uses `tmpfs`; the Makefile deletes it). Run one
worker per port: a second local worker logs `worker metrics server not
started` and keeps working.

## Why unbounded labels are avoided

Every distinct label combination is a separate time series that Prometheus
keeps in memory and on disk. A label taking a value per user, task or raw URL
would create a new series for every user, task or URL seen, so memory, scrape
size and query time grow with traffic instead of with the code base, until
Prometheus is slowed or killed. It would also put identifiers into a system
that is usually less protected than the database.

So labels only take values from small, fixed sets:

- `route` is the **route template** (`/tasks/{task_id}`), never the raw path;
  requests that match no route share `route="unmatched"`, so a scanner trying
  random URLs adds one series, not thousands;
- `method` is one of the standard HTTP methods, anything else is `OTHER`;
- `status_class` is `2xx`/`3xx`/`4xx`/`5xx` instead of the exact code;
- `task_name` comes from the registered Celery tasks; `outcome` has three
  values.

Per-request detail (user, project, task ID, request ID, exact status, error
class) goes into the **logs**, where high cardinality costs nothing, and the
shared `request_id` links a metric spike to the requests behind it.
`tests/unit/test_http_observability.py::test_api_exposes_metrics_endpoint_without_ids_in_labels`
checks that an ID from a request path never appears in `/metrics`.

## Tracing (S6-08)

Ticket: [#65 S6-08](https://github.com/iris-wamo/engineering-excellence-group-a/issues/65).
Code: `app/observability/tracing.py`, wired in `app/main.py`.

OpenTelemetry instruments:

- **FastAPI**: one `SERVER` span per request, named by route template
  (`PATCH /tasks/{task_id}/status`). `/metrics` and the health probes are
  not traced.
- **SQLAlchemy**: one `CLIENT` span per query, with the SQL statement and
  bind placeholders (`$1::UUID`), never the bound values.
- **Redis**: one span per command; arguments are masked (`XADD ? ? ?`).
- **Service layer**: `@traced("TaskService.update_task_status")` adds an
  `INTERNAL` span with `taskflow.task_id`, `taskflow.project_id`,
  `taskflow.status.from` and `taskflow.status.to`. A failure sets the span
  status to `ERROR` and `error.type`; the exception message is not recorded.

A status update therefore produces one trace:

```text
PATCH /tasks/{task_id}/status                      SERVER
 ├─ SELECT "user" ...                              postgresql (auth)
 └─ TaskService.update_task_status                 INTERNAL
     ├─ SELECT task ... / SELECT project_member ...
     ├─ UPDATE task SET revision=..., status=...
     ├─ INSERT INTO task_status_history ...
     ├─ INSERT INTO activity_log ...
     └─ XADD / PUBLISH                             redis (task event)
```

Every JSON log line written inside a span gets `trace_id` and `span_id`, and
the `http_request` line carries the request's `trace_id`, so a log line leads
straight to its trace in Jaeger (search by Trace ID).

| Setting | Values | Default |
| --- | --- | --- |
| `TRACING_EXPORTER` | `none`, `console` (spans printed to stdout), `otlp` | `none` |
| `TRACING_SERVICE_NAME` | service name shown in Jaeger | `taskflow-api` |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | OTLP/HTTP collector, used when `otlp` | `http://localhost:4318` |

With `none`, spans are still created (so logs keep their `trace_id`) but not
exported. To see a trace without Docker:

```bash
TRACING_EXPORTER=console make run
curl -X PATCH localhost:8000/tasks/<id>/status -H "Authorization: Bearer <token>" \
  -H 'Content-Type: application/json' -d '{"status": "in_progress"}'
```

With the observability stack running (`make obs-up`), open Jaeger at
<http://localhost:16686>, service `taskflow-api`. Test:
`tests/integration/test_tracing.py`.

### Propagating trace context into Celery and Redis work

Not implemented (stretch). Today a Celery job and a Redis stream consumer start
a new trace; they are linked to the API request only through `request_id`.
To continue the same trace:

1. **Celery.** Add `opentelemetry-instrumentation-celery` and call
   `CeleryInstrumentor().instrument()` in the `worker_process_init` signal (once
   per prefork child, after the fork, together with a `TracerProvider` whose
   exporter is created in the child). On the API side the same instrumentor
   injects the W3C `traceparent` header into the task message on
   `before_task_publish`; the worker extracts it on `task_prerun`, so
   `run/taskflow.send_assignment_notification` becomes a child of the
   `PATCH /tasks/{task_id}/assign` span. This sits next to the existing
   `taskflow_request_id` header in `app/observability/celery_metrics.py`.
2. **Redis Pub/Sub and Streams.** Messages have no headers, so put the context
   in the payload: in `app/events/publisher.py` call
   `opentelemetry.propagate.inject(carrier)` and add `carrier["traceparent"]`
   to the event envelope; in the consumer, `ctx = propagate.extract(event)` and
   start the handling span with `tracer.start_as_current_span("handle task
   event", context=ctx, kind=SpanKind.CONSUMER)`. For long-lived consumers a
   span *link* to the producer is often clearer than a parent/child relation.
3. **Sampling.** Keep the default parent-based sampler so the worker follows
   the API's sampling decision instead of sampling again.

## Dashboard: Prometheus and Grafana

```bash
# .env needs GRAFANA_ADMIN_PASSWORD (see .env.example)
make obs-up      # compose.yaml + compose.observability.yaml
make obs-down
```

| Service | URL | What |
| --- | --- | --- |
| Grafana | <http://localhost:3001> | dashboard **TaskFlow overview** (home page, anonymous view; `admin` / `GRAFANA_ADMIN_PASSWORD` to edit) |
| Prometheus | <http://localhost:9090> | targets, queries, **Alerts** tab |
| Jaeger | <http://localhost:16686> | traces from both API instances (`TRACING_EXPORTER=otlp`) |

Files:

| File | Purpose |
| --- | --- |
| `compose.observability.yaml` | Prometheus, Grafana, Jaeger, blackbox exporter; switches the API to OTLP tracing |
| `monitoring/prometheus/prometheus.yml` | scrapes `api:8000`, `api-2:8000`, `celery-worker:9808` and probes `/health/ready` through the blackbox exporter |
| `monitoring/prometheus/alerts.yml` | alert rules (below) |
| `monitoring/blackbox/blackbox.yml` | `http_2xx` probe module used for readiness |
| `monitoring/grafana/provisioning/` | Prometheus and Jaeger data sources, dashboard provider |
| `monitoring/grafana/dashboards/taskflow-overview.json` | the dashboard, loaded at startup (read-only in the UI; edit the JSON) |

Panels: request rate, 5xx error rate, p95 latency, live WebSocket connections,
ready API instances, worker up, Celery failures (1h), firing alerts; then
request rate by route, error rate by status class, p95 latency by route, the
SLO panel for `GET /tasks/{task_id}` with the 250 ms line, WebSocket
connections per instance and messages sent/dropped, Celery failures and
retries, Celery throughput, Celery p95 duration, and readiness probe results.
`tests/unit/test_monitoring_config.py` fails if a panel or alert uses a
metric name the app does not export.

The readiness probe goes through the blackbox exporter because `/health/ready`
returns JSON, not Prometheus metrics: `probe_success` is 1 while it answers 200.

## SLOs

Representative endpoint: **`GET /tasks/{task_id}`**, the most frequent
authenticated read (token check, project-membership check, one task query).

| SLO | Target | Measured at 30 req/s | Measured at 100 req/s |
| --- | --- | --- | --- |
| p95 latency (server, `http_request_duration_seconds`) | **< 250 ms** | **25 ms** ✅ | 155 ms ✅ |
| Error rate (5xx share) | **< 1%** | **0.00%** (0 / 3600) ✅ | 0.00% (0 / 5923) ✅ |

Observed samples:

| Run | Load | Requests | Failures | Achieved | Client p50 / p95 / p99 / max | Server p95 |
| --- | --- | --- | --- | --- | --- | --- |
| 1 (SLO run) | 30 req/s for 120 s, 10 users | 3600 | 0 | 30.1 req/s | 13 / 20 / 96 / 374 ms | 25 ms |
| 2 (headroom) | 100 req/s for 60 s, 25 users | 5923 | 0 | 98.7 req/s | 13 / 130 / 390 / 580 ms | 155 ms |

How it was measured: locust (`scripts/locustfile_slo.py`) with
`constant_throughput` per user, so the request rate is fixed, against one
Uvicorn process (`app.main:application`, JSON logging at `INFO`, tracing on
with exporter `none`) backed by PostgreSQL 16 and Redis, on a 2 vCPU Linux
machine that also ran locust. Each request reads one of 50 seeded tasks as a
project member. "Server p95" is computed from the `http_request_duration_seconds`
histogram delta (before/after the run) of `/metrics`, i.e. the same data
the dashboard and alerts use; it is interpolated inside the histogram buckets
(25 ms, 50 ms, 100 ms, 250 ms ...), so it is coarser than the client numbers.
Client numbers include the local network hop and locust itself.

Reading the result: at 30 req/s the endpoint uses about a tenth of its latency
budget. At 100 req/s on two shared cores the tail grows (p99 390 ms) but the
p95 target still holds; the next bottleneck is CPU in the single Uvicorn
process, not the database.

Reproduce (API running against a migrated database):

```bash
make slo-load                                   # 30 req/s for 120 s
RPS=100 DURATION=60 USERS=25 make slo-load
OUT=slo.json make slo-load                      # also write the JSON summary
```

## Alerts

`monitoring/prometheus/alerts.yml`, evaluated every 15 s. They show in the
Prometheus **Alerts** tab and in the dashboard's *Firing alerts* stat (no
Alertmanager is configured, so nothing is sent).

| Alert | Condition | For | Severity |
| --- | --- | --- | --- |
| `TaskflowApiHighErrorRate` | 5xx share of API requests > 5% | 5m | critical |
| `TaskflowApiHighLatency` | API p95 > 1 s | 10m | warning |
| `TaskflowTaskReadSloErrorRate` | `GET /tasks/{task_id}` 5xx share > 1% (SLO) | 5m | warning |
| `TaskflowTaskReadSloLatency` | `GET /tasks/{task_id}` p95 > 250 ms (SLO) | 5m | warning |
| `TaskflowApiNotReady` | `/health/ready` not 200 (`probe_success == 0`) | 1m | critical |
| `TaskflowApiDown` | API `/metrics` cannot be scraped | 1m | critical |
| `TaskflowWorkerDown` | worker `:9808/metrics` cannot be scraped | 2m | critical |
| `TaskflowCeleryTaskFailures` | any task failed for good in 10 minutes | – | warning |
| `TaskflowCeleryRetrySpike` | > 10 retries per minute for one task | 10m | warning |

`/metrics` and the health routes are excluded from the API-wide error and
latency rules so scrapes and probes do not dilute them. The SLO alerts fire
before the API-wide ones because their thresholds are tighter; the `for:`
durations stop a single slow scrape interval from paging anyone.

## Demo

```bash
make up                                          # API, worker, Redis, Postgres
curl -s -H 'X-Request-ID: demo-1' localhost:8000/tasks/00000000-0000-0000-0000-000000000000
docker compose logs api | grep demo-1            # JSON request line, 401, unauthenticated
make metrics | grep http_requests_total          # route="/tasks/{task_id}", status_class="4xx"
make demo-notification                           # enqueues assignment notifications
make worker-metrics | grep celery_task_          # succeeded / retried / failed counters
```

Tracing, dashboard and alerts:

```bash
make obs-up                                      # app + Prometheus, Grafana, Jaeger
make slo-load                                    # traffic for the dashboard
# Grafana :3001 -> TaskFlow overview; Jaeger :16686 -> service taskflow-api
docker compose logs api | grep http_request      # copy a trace_id, search it in Jaeger
docker compose stop redis                        # ~1 min later: TaskflowApiNotReady firing
docker compose start redis                       # alert resolves
docker compose stop celery-worker                # ~2 min later: TaskflowWorkerDown firing
```
