# Demo 10: CI/CD pipeline, from pull request to production

A script for recording a Loom walkthrough of the pipeline, about 10 minutes.
Each scene says **what to show** and **what to say**. Say it in your own
words; the text is there so nothing important gets skipped.

Slide: [TaskFlow CI/CD pipeline](https://claude.ai/artifact/QS5Yx5DUYWbGtiS7rM2GVP)
(one slide, three stages: CI → staging → production).

## Loom video

Paste the Loom link here.

## Before you record

Open these tabs, in this order:

| # | Tab | Link |
|---|---|---|
| 1 | The pipeline slide | https://claude.ai/artifact/QS5Yx5DUYWbGtiS7rM2GVP |
| 2 | PR #93, Checks tab | https://github.com/iris-wamo/engineering-excellence-group-a/pull/93/checks |
| 3 | Workflow files | https://github.com/iris-wamo/engineering-excellence-group-a/tree/dev/.github/workflows |
| 4 | The dev run that deployed staging | https://github.com/iris-wamo/engineering-excellence-group-a/actions/runs/49822963148 |
| 5 | PR #95, Release 2.0 (dev → main) | https://github.com/iris-wamo/engineering-excellence-group-a/pull/95 |
| 6 | The main run that asked for approval | https://github.com/iris-wamo/engineering-excellence-group-a/actions/runs/49872930211 |
| 7 | Iris deployments | https://github.com/iris-wamo/engineering-excellence-group-a/deployments/iris |
| 8 | The live API | "View deployment" on tab 7, then add `/docs` |

Checks before you press record:

- Click **View deployment** once to make sure the tunnel is up. The address
  changes when the tunnel restarts, so never type it from memory.
- The root `/` returns 404. Always open `/docs` or `/version`.
- Close anything showing secrets: `.env`, `.env.staging`, the GitHub
  environment secrets page, your terminal history.
- Zoom the browser to about 125% so the logs are readable in the video.

## Scene 1: The big picture (0:00 to 1:00)

**Show:** the slide.

**Say:**

> This is how a change in TaskFlow gets from a pull request to production.
> There are three stages. CI runs on every pull request and decides whether
> the code is allowed to merge. When we merge to `dev`, the image is built,
> pushed and deployed to staging automatically. When we merge to `main`, the
> same thing happens, but production waits for the release owner's approval,
> and then a deploy agent on our Iris server takes over.
>
> Three ideas run through the whole pipeline. The image we test is exactly the
> image we deploy. Every deploy checks itself and rolls back on its own if
> something is wrong. And nothing reaches production without approval.

## Scene 2: CI on a pull request (1:00 to 4:00)

**Show:** tab 2, PR #93's Checks tab. Point at each check as you name it.
Open tab 3 briefly to show that each check is its own workflow file.

**Say:**

> This is a real PR: the production-hardening work for issue #84. Every PR
> into `dev` or `main` runs the same six groups of checks, and the PR can't
> merge until they are all green.

Then go through them one by one.

**1. PR title and linked issue** (`pr-checks.yml`)

> The title must follow Conventional Commits, like
> `refactor(session-06): close production gaps (#84)`, and the description must
> link its issue with `Closes #84`. This keeps the history readable and the
> project board connected. It actually failed on this PR at first, because
> GitHub filled in the branch name as the title. Fixing the title made it pass.
> This check only reads text. It doesn't check out any code, so a crafted PR
> title can't run anything.

**2. Lint, format and type check** (`code-quality.yml`)

> Ruff lint, Ruff format check and Mypy. The style debates stay out of code
> review because the tool decides.

**3. Pytest** (`tests.yml`)

> This is the most important one. The job starts real Postgres 16, Mongo 7 and
> Redis 7 containers, not mocks. It runs every Alembic migration from scratch,
> then runs `alembic check`, which fails if someone changed a model without
> writing a migration. Then it runs the unit tests and the integration and API
> tests: 525 in total.

**4. Security** (`security.yml`)

> Three scans. TruffleHog looks for secrets that were committed by mistake.
> Bandit is static analysis of our Python code. pip-audit checks every locked
> dependency against known vulnerabilities. It also runs every Monday morning,
> because a dependency can become vulnerable without anyone touching our code.

**5. Build, smoke test and push image** (`docker-image.yml`)

> We build the production Docker image: multi-stage, with no dev tools, running
> as a non-root user. Then we actually start it and wait for `/health/ready`.
> If the container doesn't become healthy, the PR fails. On a PR it stops
> here and nothing is pushed.

**Also mention:**

> Every GitHub Action we use is pinned to an exact commit SHA instead of a
> version tag, so nobody can change the code we run behind our back. And
> `main` is protected: a PR needs approval from someone other than the last
> person who pushed, and admins have to follow that rule too.

## Scene 3: CD to staging (4:00 to 6:00)

**Show:** tab 4, the `dev` push run for PR #93. Open the **Build, smoke test
& push image** job, then the **Deploy to staging** job and expand its steps.

**Say:**

> When the PR merges into `dev`, the same workflow runs again, but this time
> it goes further.

**1. Push the image**

> The image that passed the smoke test is pushed to GitHub's container
> registry, for both amd64 and arm64. It gets two tags: `sha-` plus the commit,
> and the app version, for example `0.6.0`.

**2. Deploy to staging** (`release-staging.yml` and `scripts/release.sh`)

> Staging secrets come from the GitHub `staging` environment. They are never
> in the repo or in the image. The release script first deploys the last
> known-good release, so there is always something to go back to. Then it
> deploys the new tag and runs the migrations.

**3. Self-checks**

> It isn't done just because the container started. It waits for
> `/health/ready`, and the health check must report the commit we expect, so
> we know the new code is the code that's running. Then a smoke test calls
> the API like a real user: an anonymous request must get a 401, then it signs
> up, logs in and reads data with the token.

**4. Automatic rollback**

> If any of that fails, the script rolls back on its own. A release is
> recorded as tag, config and image digest, so a rollback restores the exact
> image bytes and the config that was live with them, even if a tag has
> moved since.

## Scene 4: Production on Iris (6:00 to 9:00)

**Show:** tab 5 (PR #95), then tab 6 (the `main` run). Point at the
**Request the Iris deploy** job and its approval.

**Say:**

> Going to production is a release PR from `dev` to `main`. This one is
> Release 2.0. It runs the same CI checks and needs a teammate's approval.

**1. The approval gate**

> After the merge, the image is built and pushed the same way. Then the
> "Request the Iris deploy" job stops and waits. It uses the `iris-approval`
> environment, which requires the release owner's approval, only works from
> `main`, and can't be bypassed by admins. Nothing goes to production until a
> person says go.

**2. The deploy request**

> Once approved, the job creates a GitHub Deployment for the `iris`
> environment. The important part is its payload: the image **digest**, the
> `sha256:` hash, not a tag. Tags can move; a digest can't. So production
> runs exactly the bytes that CI tested.

**Show:** tab 7, the Iris deployments page.

**3. The Iris deploy agent**

> The Iris server runs a deploy agent that watches GitHub for deployments.
> Before it does anything, it checks that the request came from `main`, from an
> approved push run of our Docker image workflow. Then it pulls that exact
> image and starts our stack: database, migrations, API, Celery worker and
> beat, Flower, Prometheus, Grafana and Jaeger.

**4. Production checks and rollback**

> Then it verifies three things. `/version` must return the commit we
> deployed. `/tasks` without a login must return 401, which proves
> authentication is switched on. And the Celery workers must be running with
> zero restarts. If any check fails, it rolls back to the previous image
> automatically.

**5. The result on GitHub**

> When it passes, the agent marks the deployment as successful and attaches
> the public URL. That's this **View deployment** button, so anyone on the team
> can open production from GitHub. If the tunnel restarts and the address
> changes, the agent posts the new one.

**Show:** click **View deployment**, add `/docs`, then open `/version`.

> Here's the API running in production, and `/version` shows the exact commit
> that's live. It matches the commit on `main`.

## Scene 5: Wrap-up (9:00 to 10:00)

**Show:** the slide again.

**Say:**

> To sum up: every change is checked six ways before it can merge. The image
> we test is the image we deploy, by digest. Staging and production both check
> themselves after every deploy and roll back automatically. And nothing
> reaches production without the release owner's approval.
>
> What we'd add next: CodeQL for deeper security analysis, a check that
> blocks two Alembic heads, and a one-click rollback from GitHub.

## If someone asks

**Why deploy by digest instead of a tag?**
A tag like `0.6.0` or `latest` can be pushed again and point to different
code. A digest is a hash of the image itself, so it can't change.

**What happens if a migration breaks staging?**
The release isn't ready, so `release.sh` rolls back to the previous image and
config. The failed run shows the logs.

**Can someone deploy to production without approval?**
No. The approval environment only allows `main` and needs the release owner,
admins can't bypass it, and the Iris agent rejects requests that don't come
from an approved push run on `main`.

**Why test against real databases?**
Mocks don't catch broken migrations, SQL errors or time zone bugs. For
example, the test for the timestamp fix (#84) saves a deadline with a `+05:00`
offset and checks Postgres returns the same moment in UTC; only a real
database can show that.

**Where are the secrets?**
In GitHub environments (`staging`) and on the Iris server
(`/home/iris/secrets/eng-exc-a/taskflow.env`). Never in the repo or the image,
and TruffleHog checks every PR for leaks.
