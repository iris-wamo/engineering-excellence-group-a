from fastapi import FastAPI
from fastapi.responses import RedirectResponse
from taskflow_shared.logging import RequestIDMiddleware

from app.api.v1.routes.auth import router as auth_router
from app.api.v1.routes.health import router as health_router
from app.api.v1.routes.imports import router as imports_router
from app.api.v1.routes.metrics import router as metrics_router
from app.api.v1.routes.projects import router as projects_router
from app.api.v1.routes.tasks import router as tasks_router
from app.api.v1.routes.users import router as users_router
from app.api.v1.routes.version import router as version_router
from app.api.v1.routes.websockets import router as websockets_router
from app.core.config import settings
from app.core.logging_config import (
    configure_taskflow_websocket_logging,
    configure_uvicorn_query_token_redaction,
)
from app.core.redis import redis_lifespan
from app.db.database import engine
from app.observability.http import ObservabilityMiddleware
from app.observability.structured_logging import configure_logging
from app.observability.tracing import configure_tracer_provider, instrument_api

configure_uvicorn_query_token_redaction()
configure_taskflow_websocket_logging()
configure_logging(service="api", level=settings.LOG_LEVEL)

app = FastAPI(
    title="TaskFlow API",
    description="Internal Team Work Management Backend — Session 6: WebSockets, CI/CD & Observability. Shipped through CI, staging and Iris.",
    version="0.7.4",
    lifespan=redis_lifespan,
)

# Public: /auth/signup, /auth/login, /health, /health/live, /health/ready,
# /version.
# Every other router attaches get_current_user at router level
# (enforced by tests/auth/test_route_protection.py).
app.include_router(health_router)
app.include_router(version_router)
app.include_router(auth_router)
app.include_router(users_router)
app.include_router(tasks_router)
app.include_router(projects_router)
app.include_router(imports_router)
app.include_router(websockets_router)
app.include_router(metrics_router)


@app.get("/", include_in_schema=False)
async def root() -> RedirectResponse:
    """Send visitors of the bare address (GitHub's "View deployment") to the API docs."""
    return RedirectResponse(url=app.docs_url or "/docs")


configure_tracer_provider(
    settings.TRACING_SERVICE_NAME, app.version, settings.TRACING_EXPORTER
)
instrument_api(app, engine)


@app.get("/health", tags=["health"])
def health_check():
    return {"status": "ok"}


# Wrap outside FastAPI error handling so unexpected failures also carry a request ID.
application = RequestIDMiddleware(ObservabilityMiddleware(app))
