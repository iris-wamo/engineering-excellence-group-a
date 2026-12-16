# CI/CD: quality gate (S6-01) and Docker image (S6-02)

Every pull request into `dev` or `main` must pass the same checks before it can
merge. This page lists the checks, where their failures show up, and how the
pipeline stays reproducible.
[Docker image and health checks](#docker-image-and-health-checks-s6-02) covers
how the API is packaged and probed. Staging and rollback (S6-03) are in [release.md](release.md).

## The gate at a glance

| Workflow file | Job (required check name) | What it catches |
| --- | --- | --- |
| `code-quality.yml` | **Lint, format & type check** | Ruff lint errors, unformatted code, mypy type errors in `app/` |
| `tests.yml` | **Pytest** | Failing unit tests, failing integration/API tests against real Postgres, Redis and MongoDB, broken migrations |
| `security.yml` | **Secret scan** | Credentials committed in the PR's commits (TruffleHog) |
| `security.yml` | **Bandit (SAST)** | Medium/high severity insecure code patterns in `app/` |
| `security.yml` | **Dependency audit** | Known CVEs in the locked runtime dependencies (pip-audit) |
| `docker-image.yml` | **Build, smoke test & push image** | An image that fails to build, or a container that does not become ready (S6-02) |
| `pr-checks.yml` | **PR title and linked issue** | A title that is not `<type>(<scope>): <description>` (it becomes the squash commit), or a description without `Closes #N` / `Refs #N` |

All three workflows run on `pull_request` and `push` to `dev` and `main`, and can
be started by hand (`workflow_dispatch`). `security.yml` also runs every Monday
at 06:00 UTC, so a CVE published after a merge is still caught. Each workflow
points at the session folder through one `SESSION_DIR` variable.

## What each check does

### Lint, format & type check
1. `uv sync --frozen` installs exactly what `uv.lock` says. If `pyproject.toml`
   and `uv.lock` disagree, this step fails instead of resolving new versions.
2. `ruff check --output-format=github .` lints. Errors are shown inline on the
   PR's "Files changed" tab.
3. `ruff format --check .` fails if any file is not formatted. CI never rewrites
   code; run `make format` locally.
4. `mypy app` type-checks the application package.

These mirror the pre-commit hooks in `.pre-commit-config.yaml`, so a commit
that passes the hooks locally passes this job.

### Pytest
The job starts three service containers (Postgres, MongoDB, Redis) with health
checks, waits until they are healthy, then:

1. `uv sync --frozen`
2. `alembic upgrade head` against the test database, so a broken migration fails
   the gate before any test runs.
3. `alembic check` compares the migrated schema with the SQLAlchemy models and
   fails if they differ: a model changed without a migration (or the reverse)
   is caught here instead of in production. A unit test also fails the PR if
   the migrations have two heads or one lacks `downgrade()`.
4. **Unit tests**: `pytest tests/unit`
5. **Integration and API tests**: `pytest --ignore=tests/unit` (everything else:
   `tests/integration`, `tests/auth` and the API tests in `tests/`)

The two test steps are separate so the checks page shows which layer broke.
They are still one job, so the required check is a single **Pytest** entry.

**Missing services fail, they don't skip.** Locally, tests that need Redis skip
with "Redis is not running" so the suite still runs without Docker. CI sets
`TESTS_REQUIRE_SERVICES=1`, and a hook in `tests/conftest.py` turns those skips
into failures. Without this, a broken Redis container would skip 18+ tests and
the gate would stay green.

### Secret scan
TruffleHog scans the commits in the push or PR (full history is fetched so it
can diff) and reports verified and unverified-but-possible secrets. If it fires:
rotate the credential first, then remove it from the branch. Deleting it in a
later commit does not remove it from history.

### Bandit (SAST)
`bandit -r app -ll` reports medium and high severity findings only. A justified
false positive is silenced on that line with `# nosec <TEST_ID>` plus a comment
explaining why, never by lowering the threshold.

### Dependency audit
`uv export --frozen --no-dev` writes the locked runtime dependencies, then
`pip-audit --strict` checks them against the PyPI advisory database.
`taskflow-shared` is excluded because it is a GitHub tarball, not a PyPI
package, so it has no advisory data. Fix a finding by bumping the package in
`pyproject.toml`, running `uv lock`, and committing the new `uv.lock`.

## Where failures show up

- **PR page → Checks section**: each required check shows pass/fail. The merge
  button stays disabled until all five pass and the review rule is met.
- **Actions tab → the run → the job → the failing step**: full logs. Because
  each tool is its own step (e.g. "Ruff format check", "Unit tests"), the red
  step name usually tells you the cause before you open the log.
- **Files changed tab**: ruff lint errors are annotated on the exact line.
- **Run locally first**: `make quality` (lint, format check, mypy, tests) and
  `make precommit` run the same tools before you push.

## Reproducible builds: locking, pinning and caching

The aim: the same commit gives the same result today and next month.

| What | How it is fixed in place |
| --- | --- |
| Python dependencies | `uv.lock` plus `uv sync --frozen` / `uv export --frozen`. CI never resolves versions. |
| uv itself | `UV_VERSION` in each workflow's `env`, passed to `setup-uv`. |
| Bandit and pip-audit | `BANDIT_VERSION` and `PIP_AUDIT_VERSION` in `security.yml`, run as `uvx bandit==…`. |
| GitHub Actions | Pinned to a full commit SHA with the version in a comment, e.g. `actions/checkout@3d3c42e… # v7.0.1`. A tag can be moved to different code; a SHA cannot. |
| App image base and uv | `python:3.12.13-slim-bookworm` and `ghcr.io/astral-sh/uv:0.13.13` in the `Dockerfile`, never `latest`. |
| Service images | Exact patch tags (`postgres:16.16-alpine3.25`, `redis:7.4.12-alpine`, `mongo:7.0.48`), the same tags as `compose.yaml`, so CI and local Docker run the same versions. |

**Caching.** Every `setup-uv` step has `enable-cache: true` keyed on
`uv.lock`. Downloaded packages are reused between runs and the cache is thrown
away whenever the lockfile changes, so caching speeds builds up without ever
changing what gets installed.

**Bumping a pin.** Change the version in one PR on its own (for an action:
look up the new tag's commit SHA and update the SHA and the comment together).
The PR runs the full gate against the new version before anyone depends on it.

## Branch protection

`dev` is protected by the `protect-dev` repository ruleset:

- Pull request required, with **2 approving reviews** and all review threads resolved.
- Required status checks: **Lint, format & type check**, **Pytest**,
  **Secret scan**, **Bandit (SAST)**, **Dependency audit**.
- **Signed commits** required (set up SSH or GPG signing before your first push).
- Force pushes and branch deletion blocked.

`main` must have the same required checks so the end-of-session release PR
(`dev` → `main`) cannot merge while anything is red.

<!-- Screenshot of the ruleset settings page goes here, e.g.
![protect-dev ruleset](images/ci-cd-branch-protection.png) -->

## Working with the gate

- Branch from the latest `dev`; one ticket per branch.
- Keep work for Session 6 inside `session-06-websockets-cicd-observability/`.
  Changes to `.github/workflows/` go through the CI/CD owner.
- If a required check is red, fix it on the branch and push again. Do not
  ask an admin to bypass the ruleset: a bypassed gate is not a gate.

## Docker image and health checks (S6-02)

### Health endpoints

Both are public (no token), so orchestrators, the CI smoke test and the release
script can call them. Responses name dependencies only: no hostnames,
connection strings or error messages.

| Endpoint | Checks | Healthy | Unhealthy |
| --- | --- | --- | --- |
| `GET /health/live` | Nothing: the process answered | `200 {"status":"ok","version":"0.6.0","commit":"<git sha>"}` | No response |
| `GET /health/ready` | `SELECT 1` on Postgres, `PING` on Redis, each with a 2 s deadline | `200 {"status":"ready","checks":{"postgres":"ok","redis":"ok"},"failing":[]}` | `503 {"status":"not_ready","checks":{...,"redis":"unavailable"},"failing":["redis"]}` |

`GET /version` is public too and answers a different question: which release is
running, not whether it is healthy. It returns
`200 {"version":"0.6.0","git_sha":"<git sha>","environment":"production"}`
(`git_sha` is `"unknown"` when running from source; `environment` comes from
`APP_ENV`). A deploy agent compares `git_sha` with the commit it deployed, so a
deploy only counts once the new release is the one answering. `/health` alone
would still say "ok" if the old container were serving.

Why two endpoints:

- **Liveness** means "restart me if I stop answering". It must not depend on
  Postgres or Redis, otherwise a Redis blip would get every API container
  restarted at once. The image's Docker `HEALTHCHECK` uses it.
- **Readiness** means "send me traffic". A release (S6-03) waits for it before
  switching over and rolls back if it never reaches 200. A load balancer stops
  routing to an instance that returns 503.

The old `GET /health` is unchanged for existing callers.

### What is in the image

The `Dockerfile` is a multi-stage build. The release image (`runtime`, the
default target) contains only what the app needs to run:

| Choice | Why |
| --- | --- |
| Dependencies installed in a `builder` stage with `uv sync --locked --no-dev` | No pytest, ruff or mypy in production, and a smaller image (about 410 MB, was 500 MB) |
| No `tests/` in the release image | Tests run in CI, not in production |
| Runs as user `app` (uid 10001), code owned by root | A compromised process cannot modify the application or install anything |
| `UV_NO_SYNC=1` | `uv run …` commands (compose, staging migrations) use the prebuilt `.venv` and never try to install packages at start-up |
| `HEALTHCHECK` on `/health/live` | Docker restarts a hung process, but a Postgres or Redis outage does not |
| uv build cache (`--mount=type=cache`) | Faster rebuilds when only the lock file changes |

A second target, `dev`, adds the dev dependency group and `tests/`. Only the
`test` service in `compose.yaml` uses it (`docker compose --profile test run
--rm test`).

### Health checks for the worker, beat and Flower

All services are built from the same image, so without their own check the
Celery containers inherited the API's `HEALTHCHECK` and showed `unhealthy`
while working. `compose.yaml` gives each one its own:

| Service | Check | Unhealthy when |
| --- | --- | --- |
| `celery-worker` | `python -m app.worker.healthcheck worker`: Celery `ping` to its own node (`celery@<hostname>`), 5 s timeout | the worker does not answer through the broker |
| `celery-beat` | `python -m app.worker.healthcheck beat`: a `celery beat` process is running | the scheduler process is gone |
| `flower` | `GET http://127.0.0.1:5555/healthcheck` (no basic auth needed) | Flower stops answering |
| `test` | disabled | one-off container |

Beat has no endpoint and writes its schedule file only when an entry runs
(hourly by default), so the file's age is not a usable signal. Tests:
`tests/unit/test_worker_healthcheck.py`.

### How CI builds the image

`.github/workflows/docker-image.yml` runs on every pull request into `dev` or
`main`, and on every push to `dev`:

1. Reads the version from `pyproject.toml` (`[project] version`). A unit test
   keeps `app.version` equal to it.
2. Builds the image with `docker/build-push-action` into the runner's Docker
   engine, passing the commit SHA as `GIT_SHA` (reported by `/health/live`).
3. **Smoke test:** starts the container with configuration only from
   environment variables and `RUN_MIGRATIONS=true`, against real Postgres and
   Redis service containers. The job fails if `/health/ready` is not 200 within
   60 seconds or the container exits, and prints the container logs.
4. **Pull requests stop here** (build and test only, nothing pushed).
   **On a push to `dev`** it logs in to GHCR with the workflow's own
   `GITHUB_TOKEN` and pushes a **multi-arch** image: `linux/amd64` (from the
   cache of the image that just passed the smoke test) and `linux/arm64`
   (built under QEMU, so Apple Silicon Macs and ARM servers run it natively).
   The arm64 build was verified natively on an Apple Silicon Mac; QEMU makes
   it slower, which is why it only runs on `dev`, never on PRs.
5. **Automatic deploy to staging:** the `deploy-staging` job then releases
   the new `sha-<commit>` tag to the staging simulation through
   `release-staging.yml` (readiness, smoke test, automatic rollback to the
   previous `dev` image). See [release.md](release.md).

Tags pushed for each merge to `dev`:

| Tag | Example | Meaning |
| --- | --- | --- |
| `sha-<short commit>` | `ghcr.io/iris-wamo/taskflow-api-group-a:sha-95117da` | Immutable: exactly one commit. Releases and rollbacks deploy this tag. |
| `<version>` | `ghcr.io/iris-wamo/taskflow-api-group-a:0.6.0` | Newest `dev` build of that version. Moves on each merge until the version is bumped. |

There is no `latest` tag. The image also carries the standard OCI labels
(`org.opencontainers.image.revision`, `.version`, `.source`), so
`docker inspect` on any copy shows which commit it came from.

**Why `-group-a`:** GHCR package names are shared across the whole `iris-wamo`
organisation. `ghcr.io/iris-wamo/taskflow-api` already belongs to Group B's
repository, and pushing to it fails with `permission_denied: write_package`.
Keep the suffix so the two groups never overwrite each other's tags.

### Pull and run a specific tag

```bash
# Private packages need a token with read:packages first:
#   echo "$GHCR_TOKEN" | docker login ghcr.io -u <github-user> --password-stdin
docker pull ghcr.io/iris-wamo/taskflow-api-group-a:sha-95117da

docker run -d --name taskflow-api -p 8000:8000 \
  --env-file .env.staging \
  -e RUN_MIGRATIONS=true \
  ghcr.io/iris-wamo/taskflow-api-group-a:sha-95117da

curl -s localhost:8000/health/ready   # 200 once Postgres and Redis respond
curl -s localhost:8000/health/live    # shows the version and commit running
```

To build the same image locally, run `make image`. It tags the image with your
current commit and the version.

### Configuration and secrets

The image contains code and locked dependencies only. All configuration
(`POSTGRES_*`, `REDIS_URL`, `JWT_SECRET_KEY`, `MONGO_URI` and so on) comes from
environment variables at `docker run` time, through `-e` or `--env-file`.
`.dockerignore` excludes `.env`, so a local secrets file is never copied into
an image layer. The CI smoke test uses throwaway, CI-only values. Real values
belong in the deployment environment (S6-03), never in the `Dockerfile` or the
workflow.
