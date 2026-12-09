import logging

from fastapi import FastAPI
from taskflow_shared.logging import RequestIDMiddleware

from app.api.v1.routes.auth import router as auth_router
from app.api.v1.routes.imports import router as imports_router
from app.api.v1.routes.projects import router as projects_router
from app.api.v1.routes.tasks import router as tasks_router
from app.api.v1.routes.users import router as users_router
from app.api.v1.routes.websockets import router as websockets_router
from app.core.redis import redis_lifespan
from app.observability.logging import UvicornTokenRedactionFilter

for logger_name in ("uvicorn.error", "uvicorn.access"):
    uvicorn_logger = logging.getLogger(logger_name)
    if not any(
        isinstance(log_filter, UvicornTokenRedactionFilter)
        for log_filter in uvicorn_logger.filters
    ):
        uvicorn_logger.addFilter(UvicornTokenRedactionFilter())

app = FastAPI(
    title="TaskFlow API",
    description="Internal Team Work Management Backend — Session 6: WebSockets, CI/CD & Observability",
    version="0.5.0",
    lifespan=redis_lifespan,
)

# Public: /auth/signup, /auth/login, /health. Every other router attaches
# get_current_user at router level (enforced by tests/auth/test_route_protection.py).
app.include_router(auth_router)
app.include_router(users_router)
app.include_router(tasks_router)
app.include_router(projects_router)
app.include_router(imports_router)
app.include_router(websockets_router)


@app.get("/health", tags=["health"])
def health_check():
    return {"status": "ok"}


# Wrap outside FastAPI error handling so unexpected failures also carry a request ID.
application = RequestIDMiddleware(app)
