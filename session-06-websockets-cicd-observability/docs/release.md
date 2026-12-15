# Staging release and rollback (S6-03)

> **This is a simulation.** "Staging" is a Docker Compose stack on a developer
> machine (or a GitHub Actions runner), not a cloud environment. The steps,
> checks and rollback logic are the real ones; [the last section](#what-would-change-for-a-real-production-deployment)
> lists what changes for production.

## The path from a commit to staging

```
PR ──▶ quality gate (5 checks + image smoke test) ──▶ merge to dev
                                                        │
                       CI builds the image ONCE, smoke-tests it, pushes it
                                                        ▼
                 ghcr.io/iris-wamo/taskflow-api-group-a:sha-<commit>
                                                        │
                    make release TAG=sha-<commit>   (pull, never rebuild)
                                                        ▼
                         wait for /health/ready + matching commit
                           ├─ ready    → release recorded as current
                           └─ not ready → automatic rollback to previous
```

The image is built once in CI and every environment pulls that same image by
its SHA tag ("build once, deploy many"). Staging never runs `docker build`, so
what staging tests is byte-for-byte what CI tested and what production would run.

## Release and rollback

All commands run from `session-06-websockets-cicd-observability/`. Staging uses
port **8100** on `127.0.0.1` only and does not publish Postgres or Redis, so it runs alongside the
dev stack.

| Command | What it does |
| --- | --- |
| `make release TAG=sha-c65df8a` | Pull the tag, deploy it, wait for readiness; roll back automatically on failure |
| `make release TAG=<tag> CONFIG=<file>` | Same, with a per-release config override layered on top |
| `make staging-status` | Current and previous release, live/ready responses, recent history |
| `make rollback` | Manually go back to the previous release |
| `make staging-down` | Stop staging (data volume and release history are kept) |

Tags are found on the package page
(`github.com/orgs/iris-wamo/packages` → `taskflow-api-group-a`) or in the
"Docker image" workflow summary of any merge to `dev`.

### What `make release` does

1. **Validates the tag.** Only `sha-<commit>` or a version like `0.6.0` is
   accepted. `latest` is refused.
2. **Pulls the image and pins it by digest** (`repo@sha256:…`). From here on
   only the digest is used, so a rollback gets exactly the same bytes even if a
   moving tag such as `0.6.0` is later pushed again. If the tag does not exist,
   the release stops here and nothing running is touched.
3. **Migrates the database with the new image** (`alembic upgrade head` in a
   one-shot `migrate` container) **before** touching the running API. If the
   migration fails, the old API keeps serving and there is nothing to roll
   back (`migrate_failed` in history).
4. **Replaces the API** container with the new image.
5. **Waits up to 60 s** (`READY_TIMEOUT`) until `/health/ready` returns 200
   **and** `/health/live` reports the commit baked into the image (`GIT_SHA`).
   The commit check proves the new container is the one answering, not a
   leftover one. If the container exits, it fails immediately instead of waiting.
6. **Runs the API smoke test** (`scripts/smoke_release.py`): `GET /tasks`
   without a token must be 401, then a smoke user signs up (or already exists),
   logs in, reads `/auth/me` and lists `/tasks`. Readiness only proves the
   process can reach Postgres and Redis; this proves the API works end to end.
   A release that is ready but fails the smoke test is treated as failed.
7. **Success:** records the release as current and the old one as previous.
   **Failure:** prints the last API log lines, starts the previous release (its
   digest **and** its config) **without migrating**, waits for it to be ready
   and smoke-tested, and exits non-zero.

A release is `(tag, config file, image digest)`. Config changes break releases
as often as code does, so a rollback restores both.

### Migrations and rollback

The API container never migrates on start (`RUN_MIGRATIONS=false` in
`staging/staging.env`). Migrations run once per deploy, in their own step, and
**never on rollback**. This matters when a failed release has already migrated:

- The database is now on the new revision, which the previous image does not
  know. If the previous image ran `alembic upgrade head` on start, it would
  crash with `Can't locate revision`, and the rollback itself would fail.
- Because a rollback does not migrate, the previous image simply starts on the
  newer schema. That only works if migrations are **backward compatible**
  (expand/contract): add nullable columns or new tables first; drop or rename
  only in a later release, once no running version uses the old shape.
- To undo the schema too, run the new image's `alembic downgrade` (only the
  newer image contains that migration's `downgrade()`), then roll back.

Tested with a throwaway image that adds a column and then fails readiness: the
database moved to the new revision, the rollback started the previous image
without migrating, and it became ready on the newer schema. Running the old
image's migration step instead fails with `Can't locate revision`.

State is kept in `.staging/` (git-ignored):

| File | Content |
| --- | --- |
| `.staging/current` | Tag, config and image digest of the release now live |
| `.staging/previous` | The last known-good release before it (rollback target) |
| `.staging/history.log` | Every attempt: time, action, tag, config, result, image digest |

### Reproducible bad release

Two committed configs reproduce a bad release on purpose:

| Config | What breaks | Caught by |
| --- | --- | --- |
| `staging/bad-config.env` | Redis host does not exist, so the API cannot start | Readiness |
| `staging/broken-login.env` | Invalid JWT algorithm: the API is up and ready, but every login returns 500 | API smoke test (readiness alone would have accepted it) |

`staging/bad-config.env` points the API at a Redis host that does not exist:

```bash
make release TAG=sha-c65df8a                                  # known-good
make release TAG=0.6.0 CONFIG=staging/bad-config.env          # bad release
```

Observed output of the bad release:

```
==> Pinned to ghcr.io/iris-wamo/taskflow-api-group-a@sha256:57f4e29f… (commit: c65df8a2cf7d)
==> Migrating database (alembic upgrade head)
==> Starting API 0.6.0 (…, config: staging/bad-config.env)
xx  API container exited before becoming ready
xx  Release 0.6.0 FAILED its readiness check. Last API logs:
api-1  | redis.exceptions.ConnectionError: Error -2 connecting to redis-does-not-exist:6379.
api-1  | ERROR:    Application startup failed. Exiting.
==> AUTOMATIC ROLLBACK to sha-c65df8a (config: staging/no-override.env), without migrating
==> Ready: {"status":"ok","version":"0.6.0","commit":"c65df8a2cf7d…"}
==> Rolled back. sha-c65df8a is live again; 0.6.0 was not released.
```

Other failures it guards against:

| Attempt | Result | Tested |
| --- | --- | --- |
| `make release TAG=sha-deadbee` (tag not in GHCR) | Pull fails, nothing changed (`pull_failed` in history) | Yes |
| `make release TAG=latest` | Refused before doing anything | Yes |
| Bad release that **adds a migration**, then fails readiness | Database stays on the new revision; previous image starts without migrating and is ready | Yes (throwaway test image) |
| **Ready but broken**: `CONFIG=staging/broken-login.env` (invalid JWT algorithm) | `/health/ready` is 200, but the smoke test gets HTTP 500 on login; automatic rollback | Yes |
| The new image's migration fails | Old API untouched and still serving (`migrate_failed`) | Yes (throwaway test image) |
| Database unreachable during deploy | Caught at the migration step; old API untouched | Yes |
| App starts but stays not ready | `/health/ready` keeps returning 503; timeout after `READY_TIMEOUT`, then automatic rollback | Yes (`READY_TIMEOUT=15`; tested before migrations moved to their own step, logic unchanged) |
| Redeploying the release that is already live | Rollback target is kept, not overwritten | Yes |
| Deploying an image older than the database schema as a new release | Its migration step fails (`Can't locate revision`), nothing changed; use `make rollback` instead | Yes |
| The rollback target is not ready either | Exit code 3 and "ROLLBACK FAILED": staging is down and needs a person | Code path only |

## Staging through GitHub (automatic, with optional approval)

`.github/workflows/release-staging.yml` runs the same `scripts/release.sh` on a
GitHub runner, inside the **`staging` GitHub Environment**. It runs:

- **Automatically after every merge to `dev`**: `docker-image.yml` pushes the
  image, then its `deploy-staging` job releases that `sha-<commit>` tag. The
  known-good rollback target is the image of the previous `dev` commit.
- **By hand**: Actions → **Release to staging (simulation)** → Run workflow,
  with any tag and optionally one of the bad-release configs.

In the environment:

- **Required reviewer:** the job waits on the Actions page until a reviewer
  approves the deployment. Who approved, and when, is kept on the run.
- **Environment-scoped secrets:** `STAGING_POSTGRES_PASSWORD` and
  `STAGING_JWT_SECRET_KEY` exist only in the `staging` environment. Other
  workflows and PRs cannot read them.
- **Inputs:** the tag to release, the known-good tag to roll back to, and the
  config (normal, or one of the two bad-release demos).

Because a runner starts empty, the workflow first deploys the known-good tag,
then the requested tag, so the rollback path is exercised for real. The job
summary shows the release history. Until the environment secrets are set, the
job warns and uses throwaway random values (the runner's database is new for
every run), so the automatic deploy never fails just because setup is pending.

**One-time setup** (repository admin):

1. Settings → Environments → **New environment** → `staging`.
2. Tick **Required reviewers**, add at least one reviewer, save.
3. Add environment secrets `STAGING_POSTGRES_PASSWORD` and
   `STAGING_JWT_SECRET_KEY` (32+ random characters each, e.g.
   `openssl rand -hex 32`).
4. Actions → **Release to staging (simulation)** → Run workflow.

## Where secrets and configuration belong

| What | Where | Never |
| --- | --- | --- |
| Non-secret config (DB name, Redis URL, `APP_ENV`) | `staging/staging.env` (committed, reviewed like code) | Baked into the image |
| Local staging secrets | `.env.staging`, generated with random values on the first release, git-ignored, file mode 600 | Committed |
| Real staging/production secrets | GitHub **environment** secrets (or a cloud secret manager), injected at deploy time | In the repo, the image, workflow YAML or logs |
| CI-only test credentials | Plain values in the workflow (`ci_user` / `ci_password`): throwaway, only reach service containers | Reused anywhere real |

The image holds code and locked dependencies only; `.dockerignore` excludes
`.env`. The same image runs in every environment with different configuration.

## CI vs continuous delivery vs continuous deployment

| Term | Meaning | Here |
| --- | --- | --- |
| **Continuous integration** | Every change is merged often and verified automatically | The PR gate: lint, types, tests, security, image smoke test |
| **Continuous delivery** | Every change that passes is *releasable*: a deployable artifact exists and releasing it is one routine step, but a person decides when | Every merge to `dev` produces a tested, tagged image and is **deployed to staging automatically**; with a required reviewer on the `staging` environment, a person approves each deploy. **This is where we are.** Without a reviewer, staging itself becomes continuous deployment |
| **Continuous deployment** | Every change that passes goes to production automatically, no human step | Not done: production would need canaries, automatic rollback on live metrics and stronger test coverage first |

**Build once, deploy many:** one image per commit, promoted unchanged from CI
to staging to production. Rebuilding per environment would mean testing one
artifact and shipping another.

**Release health checks:** liveness (`/health/live`) says the process is up;
readiness (`/health/ready`) says it can serve traffic (Postgres and Redis
respond). A release is only accepted on readiness, and on the commit check, never
on "the container started".

## Fail on purpose → pass and package

The gate's job is to block bad changes. We prove it by injecting failures into
one PR, then fixing them.

**Injected failures** (one draft PR into `dev`, never merged):

| # | Injected change | Check that must block it |
| --- | --- | --- |
| 1 | Unused import in `app/main.py` (`import os`) | Lint, format & type check (ruff `F401`) |
| 2 | Badly formatted line in `app/api/v1/routes/health.py` | Lint, format & type check (ruff format) |
| 3 | `/health/live` returns `"status": "up"` instead of `"ok"` | Pytest (`test_live_is_ok_without_any_dependency`) |

Steps:

```bash
git switch -c demo/s6-03-gate-fail origin/dev
# make the three changes above, then
git commit -am "demo: inject lint, format and test failures (do not merge)"
git push -u origin demo/s6-03-gate-fail
gh pr create --draft --base dev --title "DEMO: CI gate must fail (S6-03)" \
  --body "Deliberate failures for the S6-03 demo. Do not merge."
# wait for red checks, then revert the three changes and push again
```

**Results** (fill in the run links after the demo):

| Injected failure | Blocked? | Failing run |
| --- | --- | --- |
| 1. Lint (`F401`) | _pending_ | _link_ |
| 2. Format | _pending_ | _link_ |
| 3. Test regression | _pending_ | _link_ |
| **Blocked** | **_n_ / 3** | Target: 100% |

| Fixed PR | Run |
| --- | --- |
| All checks green | _link_ |
| Versioned image produced (after merge to `dev`) | _link_ |

### Measured CI durations (green runs)

Measured on PR #80 (`fix/s6-02-ghcr-image-name`) and on its merge to `dev`
(`c65df8a`). The workflows run in parallel, so the time until a PR can merge is
the slowest one.

| Workflow | PR #80 | Push to `dev` |
| --- | --- | --- |
| Code Quality | 19 s ([run](https://github.com/iris-wamo/engineering-excellence-group-a/actions/runs/48605276561)) | 23 s ([run](https://github.com/iris-wamo/engineering-excellence-group-a/actions/runs/48606184693)) |
| Security Scan | 24 s ([run](https://github.com/iris-wamo/engineering-excellence-group-a/actions/runs/48605276749)) | 15 s ([run](https://github.com/iris-wamo/engineering-excellence-group-a/actions/runs/48606184627)) |
| Tests | 91 s ([run](https://github.com/iris-wamo/engineering-excellence-group-a/actions/runs/48605276676)) | 110 s ([run](https://github.com/iris-wamo/engineering-excellence-group-a/actions/runs/48606184792)) |
| Docker image (build, smoke test, push) | 53 s, not pushed ([run](https://github.com/iris-wamo/engineering-excellence-group-a/actions/runs/48605276704)) | 67 s, pushed `sha-c65df8a` and `0.6.0` ([run](https://github.com/iris-wamo/engineering-excellence-group-a/actions/runs/48606184996)) |
| **Wall clock (slowest)** | **~1.5 min** | **~2 min** |

A staging release of an already-pulled image took **17 s** to become ready
(measured locally); an automatic rollback took about the same.

## Reviewer view: what a green pipeline proves, and what it cannot

**A green pipeline proves:**

- The code passes lint, formatting and type checks.
- The unit and integration tests pass against real Postgres, Redis and MongoDB,
  and migrations apply to an empty database.
- The migration graph has a single head and every migration has a
  `downgrade()` (`tests/unit/test_migration_heads.py`), so two branches that
  each added a migration cannot both merge and break `alembic upgrade head`.
- No known secret patterns were committed; no medium/high Bandit findings; no
  known CVEs in the locked runtime dependencies.
- The image builds from the locked dependencies, starts with configuration from
  environment variables only, runs its migrations and becomes ready.
- On `dev`, the exact image that passed is in GHCR under an immutable SHA tag.

**It cannot prove:**

- That the tests cover the behaviour that matters. Green means "no tested thing
  broke", not "nothing broke".
- That the change is correct for users, secure against logic flaws (e.g. a
  missing authorization check with no test), or a good design. That is the
  reviewers' job.
- Behaviour under real load, real data volumes, slow networks or concurrent
  users.
- That production configuration and secrets are right. CI uses throwaway values.
- That a migration is safe on a large table, or reversible with real data.
- Anything about the WebSocket fan-out across real instances, or the workers,
  beyond what the tests simulate.

## Production on Iris

Iris is the self-hosted platform where production runs. Staging follows `dev`;
production follows `main`, so merging `dev` into `main` is the deliberate
"promote to production" step.

```
merge to main ──▶ Docker image workflow: build, smoke test, push
                                   │  ghcr.io/iris-wamo/taskflow-api-group-a@sha256:<digest>
                                   ▼
                 "Request the Iris deploy" waits for approval (iris-approval)
                                   │  records a GitHub Deployment (environment "iris")
                                   ▼
        Iris deploy agent (polls about once a minute, on the Iris machine)
          checks the request, pulls the digest, migrates, starts the stack,
          checks /version (git_sha = the commit) and an anonymous 401,
          reports success or failure; a failed release is replaced by the last good one
```

- **No secrets in GitHub for production.** The job only has `deployments: write`.
  Database passwords and `JWT_SECRET_KEY` live in an env file on Iris.
- **What the agent accepts:** a request created by GitHub Actions during an
  approved `push` run of `.github/workflows/docker-image.yml` on `main`, for the
  commit that run built, with an image from `ghcr.io/iris-wamo/taskflow-api-group-a`
  pinned by digest. Each run can request once.
- **Approving:** Actions -> the run -> "Review deployments" -> `iris-approval`.
  Reject a request you don't want released.
- **Result:** Code -> Deployments -> `iris` (success, failure with the reason,
  or error if the request was rejected).
- **Rolling back by hand:** on Iris, `deploy-agent/iris-deploy.py rollback eng-exc-a`.

One-time setup (tracked in #87): the `iris-approval` environment (required
reviewer, `main` only) and Group A's entry in the iris-platform repo
(`teams.toml`, compose file, nginx).

## What would change for a real production deployment

| Simulation | Production |
| --- | --- |
| Compose on one machine | A container platform (Kubernetes, ECS, Fly, Cloud Run) running several replicas behind a load balancer |
| The old container is replaced, so there is a few seconds of downtime | Rolling or blue/green deploy: new instances must pass readiness before receiving traffic; old ones drain and stop only after |
| Rollback = redeploy the previous tag from a local state file | The platform keeps revision history (`kubectl rollout undo`, previous task definition); release records live in the deploy tool, not on one laptop |
| Readiness checked once at deploy time | Readiness probed continuously by the load balancer; plus post-deploy checks on error rate and latency (S6-08 metrics) that can trigger rollback after release |
| Random local secrets | A secret manager or environment secrets, rotated, with access audited |
| A one-shot migrate step before the API is replaced; rollback never migrates | The same, run by the deploy tool as its own reviewed job, with expand/contract migrations enforced in review and a tested `downgrade()` for each one |
| Public multi-arch images (amd64 + arm64) | Private registry, signed images with provenance (attestations), vulnerability scanning on push |
| Postgres and Redis in containers with a local volume | Managed, backed-up, highly available databases; staging uses its own copies with realistic data |
| Staging deploys automatically from CI after each merge (on a throwaway runner); `make release` for local runs | Every environment deploys from CI only, to long-lived infrastructure, with approvals on production, an audit log, and notifications |

## Loom demo

_Link to be added after recording (also in `docs/demo-index.md` and on issue #60)._
