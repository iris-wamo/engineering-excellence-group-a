# TaskFlow API — Session 6: WebSockets, CI/CD & Observability

Engineering Excellence Program — TaskFlow Backend. Session 6 starts from the
finished Session 5 app (see [`../session-05-async-redis-celery`](../session-05-async-redis-celery))
and adds real-time updates, a release pipeline and production-style observability.

## Session 6 work

| Ticket | Area | Owner |
| --- | --- | --- |
| [#58](https://github.com/iris-wamo/engineering-excellence-group-a/issues/58) S6-01 Session setup and CI quality gate | CI/CD | Hammad |
| [#59](https://github.com/iris-wamo/engineering-excellence-group-a/issues/59) S6-02 Versioned Docker image and health/readiness checks | CI/CD | Hammad |
| [#60](https://github.com/iris-wamo/engineering-excellence-group-a/issues/60) S6-03 Staging release, rollback and CI fail/pass demo | CI/CD | Hammad |
| [#61](https://github.com/iris-wamo/engineering-excellence-group-a/issues/61) S6-04 Event contract and authenticated WebSocket endpoint | Real-time | Huzaifa |
| [#62](https://github.com/iris-wamo/engineering-excellence-group-a/issues/62) S6-05 Connection lifecycle and Redis multi-instance fan-out | Real-time | Huzaifa |
| [#63](https://github.com/iris-wamo/engineering-excellence-group-a/issues/63) S6-06 Reconnect reconciliation, demo client and measurements | Real-time | Huzaifa |
| [#64](https://github.com/iris-wamo/engineering-excellence-group-a/issues/64) S6-07 Structured logging and Prometheus metrics | Observability | Faiza |
| [#65](https://github.com/iris-wamo/engineering-excellence-group-a/issues/65) S6-08 Tracing, Grafana dashboard, alerts and SLOs | Observability | Faiza |
| [#66](https://github.com/iris-wamo/engineering-excellence-group-a/issues/66) S6-09 Redis-unavailable incident simulation and summary | Observability | Faiza |

CI quality gate (checks, pinning, branch protection): [docs/ci-cd.md](docs/ci-cd.md).

Releases ([docs/release.md](docs/release.md)):

- **Staging:** every merge to `dev` builds the image once, pushes it to GHCR and deploys it to staging, with automatic rollback.
- **Production on Iris:** a merge to `main` builds the image, waits for approval in the `iris-approval` environment, then asks the Iris deploy agent to run that exact digest; see [docs/release.md](docs/release.md#production-on-iris) ([#87](https://github.com/iris-wamo/engineering-excellence-group-a/issues/87)).
- **`GET /version`:** which release is running (`version`, `git_sha`, `environment`); the Iris agent checks it after every deploy. See [docs/ci-cd.md](docs/ci-cd.md#health-endpoints).

Hardening from [#84](https://github.com/iris-wamo/engineering-excellence-group-a/issues/84):

- **Image:** multi-stage, non-root, no dev tools or tests in the release image; see [docs/ci-cd.md](docs/ci-cd.md#what-is-in-the-image).
- **Database:** one `transaction()` helper owns commit/rollback (`app/db/transaction.py`); the pool checks connections before use and every statement has a server-side timeout (`DB_POOL_*`, `DB_STATEMENT_TIMEOUT_MS`).
- **Failed jobs:** kept in a dead-letter list and replayable (`make dlq-list`, `make dlq-replay`); see [docs/s5-09-assignment-notification.md](docs/s5-09-assignment-notification.md#7-dead-letter-list-84).
- **Transactional outbox:** task events and notification jobs are written in the same transaction as the change, so a Redis or broker outage delays them instead of losing them; see [docs/outbox.md](docs/outbox.md).
- **Timestamps:** every column is `timestamptz` in UTC; a deadline sent with an offset is converted, no longer shifted (migration `c8e1f4a6b259`).
- **Traces across the worker:** a job's spans continue the trace of the request that queued it; see [docs/observability.md](docs/observability.md#propagating-trace-context-into-celery-and-redis-work).
- **Imports:** a database error no longer returns its raw text to the caller, and a bug surfaces as a 500 instead of a "failed" import.
- **Postmortem:** [Can't locate revision after testing an unmerged migration](docs/postmortem-alembic-unknown-revision.md).

Each ticket adds its own section and docs link below as it lands. The sections
that follow describe the Session 5 baseline this session builds on.

Session 6 real-time event contract, connection lifecycle and multi-instance
Redis fan-out are documented in
[docs/realtime-contract.md](docs/realtime-contract.md).

## Session 6: Structured logging and Prometheus metrics (S6-07)

- **JSON logs** from the API and the Celery worker with `request_id`,
  `user_id`/`project_id`, `operation`, `outcome`, `duration_ms` and
  `error_category`; passwords, tokens and `Authorization` headers are redacted.
- **`GET /metrics`** on the API: request count and latency histogram by route
  template, method and status class (`make metrics`).
- **Worker metrics** on `:9808/metrics`: task success/failure/retry counters
  and a processing-time histogram (`make celery-worker`, `make worker-metrics`).
- Metric list, labels and why unbounded labels are avoided:
  [docs/observability.md](docs/observability.md).

## Session 6: Tracing, dashboard, alerts and SLOs (S6-08)

- **OpenTelemetry traces** for FastAPI, SQLAlchemy and Redis, with `trace_id`
  in every log line (`TRACING_EXPORTER=console|otlp`).
- **`make obs-up`**: Prometheus, Grafana (provisioned *TaskFlow overview*
  dashboard on :3001) and Jaeger (:16686).
- **SLO** for `GET /tasks/{task_id}`: p95 < 250 ms, errors < 1%, measured with
  `make slo-load`; alert rules in `monitoring/prometheus/alerts.yml`.
- Details and results: [docs/observability.md](docs/observability.md).

## Session 6: Redis-unavailable incident (S6-09)

- **`make incident-run`**: baseline, Redis outage and recovery with real user
  actions; `make incident-redis-down` / `make incident-restore` to do it by hand.
- Incident summary (timeline, impact, diagnosis, detection, review):
  [docs/incident-redis-down.md](docs/incident-redis-down.md); demo runbook and
  evidence: [demos/09-redis-incident](demos/09-redis-incident/demo.md).

## Session 5: Background jobs (S5-08 to S5-10)

- **Celery worker** (S5-08): `make celery-worker`, see [docs/s5-08-celery.md](docs/s5-08-celery.md).
- **Assignment notification job** (S5-09): retrying, idempotent, see [docs/s5-09-assignment-notification.md](docs/s5-09-assignment-notification.md).
- **Unread reminders on Celery Beat** (S5-10): `make celery-beat` (run exactly one), Redis overlap lock, one reminder per user per window, see [docs/s5-10-unread-reminders.md](docs/s5-10-unread-reminders.md).
- **Flower monitoring dashboard** (S5-11): `make flower`, see [docs/session-05/celery.md](docs/session-05/celery.md).

## Session 5: Redis foundation (S5-01)

Session 5 builds on the Session 4 app. Redis is available to later caching,
channeling, and background-job tasks through one async client per API process.
See [the Redis walkthrough](docs/s5-01-redis.md) for the code explanation,
connection lifecycle, demo commands, and failure behavior.

```bash
cp .env.example .env  # first setup only; set a random JWT_SECRET_KEY
make install
make docker-up
# In another terminal, in this same directory:
make redis-cli
# At the Redis prompt: PING   (expected: PONG)
```

Compose sets `REDIS_URL=redis://redis:6379/0` for API and test containers.
For Python running on your laptop, `.env.example` uses
`REDIS_URL=redis://localhost:6379/0`. Both API and test containers wait for the
Redis healthcheck to pass. Stop any earlier session stack that uses ports
8000, 5432, 27017, or 6379 before starting this complete stack.

## Overview

Session 3 shifts focus deep into the database layer of the TaskFlow application to address production-level database concerns:
- **Transaction-Safe Task Operations**: Atomic single-transaction boundary covering task updates, assignment history, status history, and activity logging with full rollback safety. (Since S5-09 the assignee notification is written after commit by a retrying Celery job; see `docs/s5-09-assignment-notification.md`.)
- **Alembic Migrations**: Safe, reproducible database migrations and schema evolution.
- **Query Optimization**: EXPLAIN ANALYZE inspection and composite indexing to eliminate slow queries.
- **ORM Query Efficiency**: Eliminating N+1 queries and controlling lazy vs eager loading behavior.
- **Concurrency & Locking**: Understanding row-level locks, transaction isolation, and deadlock prevention.
- **MongoDB Raw Payload Store**: Document storage for raw import payloads and traceability.

---


## Shared Backend Package

The application installs `taskflow-shared` from an immutable source archive at commit `82b2360ff5958b9a5f45d27d2e939ed8c73a1f3e`. The dependency source is declared in `pyproject.toml` and verified by `uv.lock`. Standard setup needs no separate package checkout:

```bash
uv sync --locked
make demo-shared
make test-foundations
```

The package supplies base settings, common error contracts, validated pagination, identifier/timestamp response fields, infrastructure enums, and request tracing. Task policies, JWT authentication, RBAC, database models, and transactions remain app-owned.

```python
from taskflow_shared.pagination import PaginationParams

pagination = PaginationParams(page=2, page_size=10)
assert pagination.offset == 10
```

Run `make run` (or `uv run uvicorn app.main:application --ws websockets --ws-max-size 65536 --ws-ping-interval 20 --ws-ping-timeout 20`) to serve the outer ASGI wrapper. These WebSocket transport options enforce the message-size limit and ping/pong heartbeat. The wrapper adds `X-Request-ID` to successful and error responses while preserving the existing bearer-token protections. The inner `app.main:app` remains available for route registration, OpenAPI, and dependency overrides in tests.

`make test-foundations` exercises the real HTTP adapters with isolated dependencies and requires no database services. Valid app settings are still required; the test setup supplies a test-only JWT key. The full application suite remains `make test`, using a migrated, dedicated test database. The standalone package's tests run in its own repository.

See [package integration](docs/shared-package-notes.md), [layer ownership](docs/architecture-boundaries.md), [testing strategy](docs/testing-strategy.md), and the [written demo](demos/01-shared-package/demo.md). Optional package development instructions are in [packages/README.md](packages/README.md).

---

## Prerequisites

- Python 3.12 or higher
- Docker and Docker Compose
- PostgreSQL database (or via Docker Compose)
- MongoDB instance (for raw task import payloads)
- `uv` package manager

---

## Quick Start

### 1. Environment Setup

Navigate to the directory:
```bash
cd session-05-async-redis-celery
```

Install dependencies using `uv`:
```bash
uv sync
```

Copy the example environment file:
```bash
cp .env.example .env
```

Update `.env` with your PostgreSQL and MongoDB credentials:
```env
POSTGRES_USER=postgres
POSTGRES_PASSWORD=postgres
POSTGRES_HOST=localhost
POSTGRES_PORT=5432
POSTGRES_DB=taskflow

MONGODB_URI=mongodb://localhost:27017
MONGODB_DB=taskflow_imports

APP_ENV=development
```

### 2. Run Database Migrations

Apply the latest Alembic migrations:
```bash
uv run alembic upgrade head
```

### 3. Start the Application

```bash
uv run uvicorn app.main:application --reload --host 0.0.0.0 --port 8000 --ws websockets --ws-max-size 65536 --ws-ping-interval 20 --ws-ping-timeout 20
```

Access API Documentation:
- Swagger UI: `http://localhost:8000/docs`
- ReDoc: `http://localhost:8000/redoc`

---

## Authentication & RBAC (Session 4)

Every endpoint except `POST /auth/signup`, `POST /auth/login` and `GET /health`
requires a JWT bearer token. Roles are `admin`, `manager` and `member`; see
[docs/rbac-authorization-matrix.md](docs/rbac-authorization-matrix.md) for who can
do what.

1. Add the JWT settings to `.env` (see `.env.example`). `JWT_SECRET_KEY` is required,
   at least 32 characters:
   ```bash
   python -c "import secrets; print(secrets.token_urlsafe(48))"
   ```
2. Apply migrations (`make migrate`). Migration `c4a7e2f19b3d` lowercases existing
   roles and makes every project owner that project's manager.
3. Create the first admin. Signup always creates members:
   ```bash
   make create-admin            # prompts for email, username, name, password
   ```
4. Optional: load demo data. 3 projects are created by the admin and 1 by a manager,
   with managers and members (all with password `Password123!`):
   ```bash
   make seed-rbac
   ```
5. Log in and call the API:
   ```bash
   TOKEN=$(curl -s -X POST localhost:8000/auth/login \
     -d "username=alice&password=Password123!" | jq -r .access_token)
   curl localhost:8000/projects -H "Authorization: Bearer $TOKEN"
   ```
   In Swagger, use **Authorize** with a username (or email) and password.

---

## Session 3 Features & Architecture

### Database Models (`app/models/`)

- `User`: User management & credentials.
- `Project`: Project management with database-level `slug` unique constraint.
- `ProjectMember`: Many-to-many user membership per project.
- `Task`: Task entity with priority, status, and assignment.
- `TaskAssignmentHistory`: Tracks previous & new assignee upon assignment changes.
- `TaskStatusHistory`: Audit trail of task status transitions.
- `ActivityLog`: Comprehensive log of task-related actions with `JSONB` details.
- `Notification`: In-app notification records for assignees and project members.

---

## Verification & Testing

### Running Tests

```bash
POSTGRES_USER=postgres POSTGRES_PASSWORD=postgres POSTGRES_DB=taskflow uv run pytest
```

Tests run against `TEST_DATABASE_URL`, which must be migrated to head first
(`DATABASE_URL=<test db url> uv run alembic upgrade head`). `tests/conftest.py`
supplies a test-only `JWT_SECRET_KEY` when none is set. The RBAC suite lives in
`tests/auth/`.

### Code Formatting & Linting

```bash
uv run ruff check .
uv run ruff format --check .
```

---

## Directory & Demo Structure

```
session-05-async-redis-celery/
├── app/
│   ├── main.py
│   ├── api/
│   ├── core/
│   ├── db/
│   ├── models/
│   ├── repositories/
│   ├── schemas/
│   ├── services/
│   └── workflows/
├── alembic/
│   └── versions/
├── demos/
│   ├── 01-transaction-safe-assignment/
│   ├── 02-alembic-migrations/
│   ├── 03-index-explain-analyze/
│   ├── 04-orm-query-breakdown/
│   ├── 05-locks-and-deadlocks/
│   └── 06-mongo-raw-import/
├── docs/
│   ├── slo-and-deliverables.md
│   ├── migration-safety-checklist.md
│   ├── db-ide-findings.md
│   ├── issue-11-schema-design.md
│   ├── research-notes.md
│   ├── workflow-design.md
│   └── code-walkthrough.md
├── scripts/
│   ├── demo_transaction_safe_assignment.py
│   └── demo_domain_workflow.py
├── tests/
│   ├── unit/                     # domain workflow + service boundary tests
│   ├── integration/              # status transition API/DB + audit/atomicity
│   └── test_*.py                 # API and database suites
└── README.md
```

---

## Common Make Commands

```bash
make install       # Install dependencies + git hooks (required): ruff+mypy on commit, pytest on push
make hooks         # (Re)install the git hooks only
make precommit     # Run all pre-commit checks manually
make lint          # Check lint issues
make format        # Format code using Ruff
make test          # Run test suite
make run           # Start development server
make migrate       # Run database migrations
make demo-assignment  # Run the transaction-safe assignment demo
make demo-workflow    # Run the task status workflow demo
```

---

## License

Part of the Engineering Excellence Program.