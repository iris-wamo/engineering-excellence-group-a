A FastAPI backend demonstrating clean REST API design, validation, consistent response models, pagination, filtering, and maintainable architecture.

This repo is organized as a series of engineering exercises, one directory per session, each building on the last.

## Sessions

### Session 01 — API Design (`session-01-api-design/`)

Build the base version of TaskFlow — a team work-management backend — with clean API contracts. This session established:

* A layered architecture (endpoint → service → repository → model) with a shared error envelope for every error response.
* SQLAlchemy models and Alembic migrations for the core data model: user, project, task, and the project_user membership join.

See `session-01-api-design/README.md` for setup instructions.

### Session 02 — Dockerized Development & Code Review Standards (`session-02-dockerized-development-and-code-review-standards/`)

Take the Session 01 API and harden it for team development. This session covers:

* Package management with `uv`, with a committed lockfile for reproducible installs.
* Code-quality tooling: ruff, mypy, pytest, and pre-commit hooks running all of the above before code reaches review.
* Dockerizing the application with `api`, `postgres`, and `test` services via Compose, plus a Makefile for common commands.
* An entrypoint script that runs migrations before the API starts, so the container can't come up against a stale schema.

See `session-02-dockerized-development-and-code-review-standards/README.md` for setup instructions.

### Session 03 — Database Transactions & Migrations (`session-03-db-transactions-migrations/`)

Moves into the database layer and the problems that show up in production:

* Task updates, assignment and status history, activity logs and notifications written in one transaction, with full rollback.
* Safe, reproducible Alembic migrations and a migration safety checklist.
* Query tuning with `EXPLAIN ANALYZE` and composite indexes, removing N+1 queries, and choosing lazy or eager loading.
* Row-level locking, isolation levels and deadlock prevention.

See [`session-03-db-transactions-migrations/README.md`](session-03-db-transactions-migrations/README.md).

### Session 04 — Shared Foundations, Domain Workflows & RBAC (`session-04-shared-backend-domain-rbac/`)

Splits common code into a shared package and adds authorization:

* `taskflow-shared`, installed from a pinned archive: base settings, error contracts, pagination, response fields and request tracing.
* A task status workflow that only allows valid transitions.
* JWT authentication and role-based access control (`admin`, `manager`, `member`); see the [authorization matrix](session-04-shared-backend-domain-rbac/docs/rbac-authorization-matrix.md).
* Normalization of raw task imports from MongoDB.

See [`session-04-shared-backend-domain-rbac/README.md`](session-04-shared-backend-domain-rbac/README.md).

### Session 05 — Async, Redis & Celery (`session-05-async-redis-celery/`)

Adds Redis and background jobs:

* A healthchecked Redis service with a persistent volume, and a shared async client managed by FastAPI's lifespan ([Redis walkthrough](session-05-async-redis-celery/docs/s5-01-redis.md)).
* A Redis cache for the task summary.
* A Celery worker, a retrying and idempotent assignment-notification job, unread reminders on Celery Beat, and Flower for monitoring.

See [`session-05-async-redis-celery/README.md`](session-05-async-redis-celery/README.md).

### Session 06 — WebSockets, CI/CD & Observability (`session-06-websockets-cicd-observability/`)

Real-time updates, a release pipeline and the ability to see what production is doing:

* An authenticated project WebSocket with an event contract, Redis fan-out across API instances, and a demo client that reconnects and reconciles through REST.
* A CI quality gate (lint, types, tests, secret scan, SAST, dependency audit), a multi-stage non-root image, and releases: `dev` deploys to staging automatically, and `main` deploys to production on Iris after approval.
* Structured JSON logs, Prometheus metrics, OpenTelemetry traces (API and Celery worker), a Grafana dashboard, alerts and SLOs.
* A Redis-outage incident simulation and write-up, and hardening from it: a transactional outbox so an outage delays events and notifications instead of losing them.

See [`session-06-websockets-cicd-observability/README.md`](session-06-websockets-cicd-observability/README.md).
