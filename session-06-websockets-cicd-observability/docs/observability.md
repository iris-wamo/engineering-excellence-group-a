# Observability: structured logs and Prometheus metrics (S6-07)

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

Prometheus scrape config for S6-08:

```yaml
scrape_configs:
  - job_name: taskflow-api
    static_configs: [{targets: ["api:8000"]}]
  - job_name: taskflow-worker
    static_configs: [{targets: ["celery-worker:9808"]}]
```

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

## Demo

```bash
make up                                          # API, worker, Redis, Postgres
curl -s -H 'X-Request-ID: demo-1' localhost:8000/tasks/00000000-0000-0000-0000-000000000000
docker compose logs api | grep demo-1            # JSON request line, 401, unauthenticated
make metrics | grep http_requests_total          # route="/tasks/{task_id}", status_class="4xx"
make demo-notification                           # enqueues assignment notifications
make worker-metrics | grep celery_task_          # succeeded / retried / failed counters
```
