# Session 1: API Design

TaskFlow is an internal backend for managing users, projects and tasks. This
session designs its REST API: resources, URLs, status codes, validation,
pagination and a consistent error format. It is built with FastAPI, async
SQLAlchemy, PostgreSQL and Alembic.

Later sessions build on this code: Docker (Session 2), transactions and
migrations (Session 3), auth and RBAC (Session 4), Redis and Celery
(Session 5), WebSockets and CI/CD (Session 6).

## Run it

Requirements: Python 3.12, [uv](https://docs.astral.sh/uv/) and a PostgreSQL
database.

```bash
cd session-01-api-design
cp .env.example .env          # then set your own Postgres user, password and DB
uv sync                       # installs the app and the dev tools (pytest, httpx)
uv run alembic upgrade head   # creates the tables
uv run uvicorn app.main:app --reload
```

Open http://localhost:8000/docs for the interactive API docs (Swagger UI).

Configuration is read from environment variables or `.env`:

| Variable | Default | Meaning |
| --- | --- | --- |
| `POSTGRES_USER` / `POSTGRES_PASSWORD` | required | Database credentials |
| `POSTGRES_HOST` / `POSTGRES_PORT` | `localhost` / `5432` | Database address |
| `POSTGRES_DB` | required | Database name |
| `DATABASE_URL` | built from the values above | Full SQLAlchemy URL, overrides them |
| `APP_ENV` | `development` | Environment name |

## Run the tests

```bash
uv run pytest
```

The tests call the API in-process (httpx `ASGITransport`) against the database
in `.env`, so run `alembic upgrade head` first. They create their own users,
projects and tasks with unique names, so they can run against a database that
already has data, but use a local development database, not a shared one.

## Endpoints

| Method | Path | Success | Errors |
| --- | --- | --- | --- |
| `GET` | `/health` | 200 `{"status": "ok"}` | — |
| `POST` | `/users` | 201 user | 409 email or username taken, 422 invalid body |
| `GET` | `/users` | 200 page of users | 422 bad paging values |
| `GET` | `/users/{user_id}` | 200 user | 404 not found |
| `POST` | `/projects` | 201 project | 422 invalid body |
| `GET` | `/projects` | 200 page of projects (`?project_status=`, `?owner_id=`) | 422 |
| `GET` | `/projects/{project_id}` | 200 project | 404 not found |
| `POST` | `/tasks` | 201 task | 404 project or assignee not found, 422 |
| `GET` | `/tasks` | 200 page of tasks (`?status=`, `?priority=`, `?project_id=`, `?assignee_id=`) | 422 |
| `GET` | `/tasks/{task_id}` | 200 task | 404 not found |
| `PATCH` | `/tasks/{task_id}/status` | 200 task | 404 not found, 422 invalid status |

Example:

```bash
curl -X POST localhost:8000/users -H 'content-type: application/json' \
  -d '{"name": "Ada Lovelace", "username": "ada", "email": "ada@example.com", "password": "secret123"}'

curl 'localhost:8000/tasks?status=in_progress&page=1&page_size=20'
```

## Design decisions

**Plural nouns, no verbs in URLs.** `/users`, `/projects`, `/tasks`; the HTTP
method says what happens. The one sub-resource, `PATCH /tasks/{id}/status`,
changes only the status, so a client cannot accidentally overwrite other fields.

**Status codes say what happened.** 201 for created, 404 when the resource (or
a referenced one, such as a task's project) does not exist, 409 for a
uniqueness conflict, 422 for invalid input (FastAPI and Pydantic validation).

**One error format.** Every application error has the same shape, with a
machine-readable code clients can branch on and a message for people:

```json
{"detail": {"error": {"code": "TASK_NOT_FOUND", "message": "Task not found"}}}
```

The codes are defined in `app/core/exceptions.py`.

**Pagination on every list.** `?page=` (default 1) and `?page_size=`
(default 10, max 100). Responses include `items`, `page`, `page_size` and
`total`, so a client can render page controls without a second request.

**API values are lowercase, database values are uppercase.** The API accepts
`todo | in_progress | done` and `low | medium | high`; the database enums are
`TODO`, `IN_PROGRESS`, … . The mapping lives in one place in the service layer,
so the database can change without breaking clients (`tests/test_enum_values.py`
pins it).

**Passwords never leave the server.** `UserResponse` has no password field; the
service stores only a hash. Session 1 uses SHA-256 with one fixed salt, which is too fast
for passwords; Session 4 replaces it with Argon2 when real login is added.

## Code layout

```
app/
  api/v1/routes/   HTTP layer: parse the request, call a service, shape the response
  api/dependencies DB session and pagination dependencies
  services/        business rules (existence checks, conflicts, enum mapping)
  repositories/    SQLAlchemy queries only
  models/          database tables
  schemas/         Pydantic request and response models
  core/            settings and error types
alembic/           migrations
tests/             API tests (users, projects, tasks, enum mapping)
```

Each layer only calls the one below it: routes do not run queries and
repositories do not raise HTTP errors.
