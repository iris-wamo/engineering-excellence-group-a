# Demo 09: Redis-unavailable incident (S6-09)

The incident summary is [`docs/incident-redis-down.md`](../../docs/incident-redis-down.md).
The runs it describes are in [`evidence/`](evidence/): `redis-stop/` (Redis
stopped) and `redis-pause/` (Redis frozen).

## Setup

```bash
cp .env.example .env              # first time; set JWT_SECRET_KEY, FLOWER_BASIC_AUTH, GRAFANA_ADMIN_PASSWORD,
                                  # and WEBSOCKET_ALLOWED_ORIGINS=http://localhost:3000 (the script's WebSocket origin)
make obs-up                       # terminal 1: app, worker, Redis, Prometheus, Grafana, Jaeger
make migrate                      # terminal 2
```

Open Grafana <http://localhost:3001> (TaskFlow overview, last 15 minutes),
Prometheus alerts <http://localhost:9090/alerts> and Jaeger
<http://localhost:16686>.

## Run

Automatic (baseline 60 s, outage 120 s, recovery 60 s, evidence written to
`demos/09-redis-incident/evidence/run-<timestamp>/`):

```bash
make incident-run                         # Redis stopped
make incident-run INCIDENT_MODE=pause     # Redis frozen
```

Or step by step:

```bash
make incident-drive                       # terminal 2: one JSON line per user action round
make incident-redis-down                  # terminal 3: inject the fault
make incident-status                      # readiness 503, failing: ["redis"]
make incident-restore                     # mitigation, waits up to 60 s for Redis healthy
```

`incident-drive` runs until you stop it (Ctrl+C). Both modes write to the
database in `.env` and leave their data behind: two users
(`incident_owner_*`, `incident_member_*`), one project (`incident-*`) and one
task per round, created 50 at a time as the run needs them. Use a local
database, not a shared one.

## What to look at

| Where | Before | During | After |
| --- | --- | --- | --- |
| Driver line | `ws_delivered: true`, `notification_queued: true`, `summary_cache: HIT`, `ready: 200` | status/assign still `200`, `ws_delivered: false`, `notification_queued: false`, summary ~300 ms `MISS`, `ready: 503` | all back; WebSocket within ~10 s |
| Grafana | ready instances 2, messages sent > 0 | ready instances 0, WebSocket messages sent 0, Celery throughput 0, error rate 0 | back |
| Prometheus alerts | inactive | `TaskflowApiNotReady` pending, then firing after ~1 min | resolved |
| Jaeger | `PATCH /tasks/{task_id}/status` with `XADD` + `PUBLISH` | same request 200, `XADD` span in error, no `PUBLISH` | normal |
| `docker compose logs api` | `PATCH ... -> 200` | `not published`, `NOT queued`, `readiness check failed`, Celery retry storm | `redis task event subscriber ready` |
| `docker compose ps` | worker healthy | worker unhealthy after ~90 s (its healthcheck pings through the broker) | healthy |

## Screenshots to keep in `screenshots/`

1. `01-dashboard-baseline.png`: overview before the fault
2. `02-dashboard-outage.png`: ready instances 0, WebSocket messages 0, error rate 0
3. `03-alert-firing.png`: Prometheus alerts page with `TaskflowApiNotReady` firing
4. `04-jaeger-trace-outage.png`: a status update trace with the failed `XADD` span
5. `05-logs-outage.png`: `docker compose logs api` showing `not published` / `NOT queued`
6. `06-dashboard-recovered.png`: overview after `make incident-restore`
