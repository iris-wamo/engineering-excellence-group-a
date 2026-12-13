# Exact base and tool versions so the same commit always builds the same image.
FROM python:3.12.13-slim-bookworm

COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /uvx /bin/

WORKDIR /app

COPY pyproject.toml uv.lock ./

RUN uv sync --frozen

COPY app ./app
COPY tests ./tests
COPY alembic ./alembic
COPY alembic.ini ./
COPY docker ./docker

RUN chmod +x docker/entrypoint.sh

# Set by CI from the commit being built; /health/live reports it so a running
# container can be traced back to its source. Declared after the dependency
# layers so a new commit does not invalidate their cache.
ARG GIT_SHA=unknown
ENV GIT_SHA=${GIT_SHA}

# Configuration and secrets come only from the environment at `docker run`
# time (env vars or --env-file). Nothing secret is copied into the image:
# .dockerignore excludes .env.

EXPOSE 8000

# Liveness only: a Postgres or Redis outage must not mark the process unhealthy
# and get it restarted. Readiness (/health/ready) is for releases and routing.
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health/live', timeout=2)"]

ENTRYPOINT ["/app/docker/entrypoint.sh"]
CMD ["uv", "run", "uvicorn", "app.main:application", "--host", "0.0.0.0", "--port", "8000", "--ws", "websockets", "--ws-max-size", "65536", "--ws-ping-interval", "20", "--ws-ping-timeout", "20"]
