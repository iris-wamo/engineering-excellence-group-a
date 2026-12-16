# syntax=docker/dockerfile:1
#
# Multi-stage build:
#   builder      installs the production dependencies into /app/.venv
#   builder-dev  the same plus the dev group (pytest, ruff, mypy)
#   dev          image for `docker compose --profile test` (target: dev)
#   runtime      the release image (default, last stage): no compilers, no
#                dev tools, no tests, runs as a non-root user
#
# Exact base and tool versions so the same commit always builds the same image.
ARG PYTHON_IMAGE=python:3.12.13-slim-bookworm

FROM ${PYTHON_IMAGE} AS base
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /bin/uv


FROM base AS builder
# Bytecode is compiled once here instead of on every container start.
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project


FROM builder AS builder-dev
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-install-project


# Shared layout of the final images: unprivileged user, and `uv run` uses the
# prebuilt .venv as is (UV_NO_SYNC) instead of trying to install anything.
FROM base AS final-base
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --no-create-home --shell /usr/sbin/nologin app
ENV PATH="/app/.venv/bin:${PATH}" \
    UV_NO_SYNC=1 \
    UV_CACHE_DIR=/tmp/uv-cache
EXPOSE 8000
ENTRYPOINT ["/app/docker/entrypoint.sh"]
CMD ["uv", "run", "uvicorn", "app.main:application", "--host", "0.0.0.0", "--port", "8000", "--ws", "websockets", "--ws-max-size", "65536", "--ws-ping-interval", "20", "--ws-ping-timeout", "20"]


FROM final-base AS dev
COPY --from=builder-dev /app/.venv /app/.venv
COPY pyproject.toml uv.lock alembic.ini ./
COPY alembic ./alembic
COPY --chmod=755 docker ./docker
COPY app ./app
COPY tests ./tests
USER app


FROM final-base AS runtime
# Dependencies first: a code-only change reuses this layer.
COPY --from=builder /app/.venv /app/.venv
COPY pyproject.toml uv.lock alembic.ini ./
COPY alembic ./alembic
COPY --chmod=755 docker ./docker
COPY app ./app

# Set by CI from the commit being built; /health/live reports it so a running
# container can be traced back to its source. Declared after the dependency
# layers so a new commit does not invalidate their cache.
ARG GIT_SHA=unknown
ENV GIT_SHA=${GIT_SHA}

# Configuration and secrets come only from the environment at `docker run`
# time (env vars or --env-file). Nothing secret is copied into the image:
# .dockerignore excludes .env.

# Liveness only: a Postgres or Redis outage must not mark the process unhealthy
# and get it restarted. Readiness (/health/ready) is for releases and routing.
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health/live', timeout=2)"]

# Code and dependencies are owned by root and only readable by this user, so
# a compromised process cannot modify the application.
USER app
