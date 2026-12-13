from __future__ import annotations

import logging
import time

from prometheus_client import Counter, Histogram
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.observability.structured_logging import current_trace_ids, log_context

logger = logging.getLogger("taskflow.http")

HTTP_REQUESTS = Counter(
    "http_requests",
    "HTTP requests handled, by route template, method and status class",
    ["method", "route", "status_class"],
)
HTTP_REQUEST_DURATION = Histogram(
    "http_request_duration_seconds",
    "HTTP response time in seconds, by route template, method and status class",
    ["method", "route", "status_class"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
)

KNOWN_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
UNMATCHED_ROUTE = "unmatched"

_QUIET_ROUTES = frozenset({"/metrics", "/health", "/health/live", "/health/ready"})

_CLIENT_ERROR_CATEGORIES = {
    400: "bad_request",
    401: "unauthenticated",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    422: "validation",
    429: "rate_limited",
}


def route_template(scope: Scope) -> str:
    route = scope.get("route")
    path = getattr(route, "path", None)
    return path if isinstance(path, str) else UNMATCHED_ROUTE


def status_class(status_code: int) -> str:
    return f"{status_code // 100}xx"


def error_category(status_code: int, exc: BaseException | None) -> str | None:
    if exc is not None:
        return "unhandled_exception"
    if status_code >= 500:
        return "server_error"
    if status_code >= 400:
        return _CLIENT_ERROR_CATEGORIES.get(status_code, "client_error")
    return None


def outcome(status_code: int) -> str:
    if status_code >= 500:
        return "server_error"
    if status_code >= 400:
        return "client_error"
    return "success"


class ObservabilityMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        start = time.perf_counter()
        status_code = 500
        exc: BaseException | None = None
        trace_ids: tuple[str | None, str | None] = (None, None)

        async def send_with_status(message: Message) -> None:
            nonlocal status_code, trace_ids
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                trace_ids = current_trace_ids()
            await send(message)

        with log_context() as context:
            try:
                await self.app(scope, receive, send_with_status)
            except BaseException as error:
                exc = error
                raise
            finally:
                if trace_ids[0] is None:
                    trace_ids = current_trace_ids()
                context["trace_id"], context["span_id"] = trace_ids
                self._record(scope, status_code, exc, start, context)

    @staticmethod
    def _record(
        scope: Scope,
        status_code: int,
        exc: BaseException | None,
        start: float,
        context: dict,
    ) -> None:
        duration = time.perf_counter() - start
        method = scope.get("method", "OTHER").upper()
        if method not in KNOWN_METHODS:
            method = "OTHER"
        route = route_template(scope)
        klass = status_class(status_code)

        HTTP_REQUESTS.labels(method, route, klass).inc()
        HTTP_REQUEST_DURATION.labels(method, route, klass).observe(duration)

        result = outcome(status_code)
        if status_code >= 500:
            level = logging.ERROR
        elif route in _QUIET_ROUTES and result == "success":
            level = logging.DEBUG
        else:
            level = logging.INFO

        path_params = scope.get("path_params") or {}
        project_id = path_params.get("project_id") or context.get("project_id")
        fields = {
            "event": "http_request",
            "operation": f"{method} {route}",
            "outcome": result,
            "duration_ms": round(duration * 1000, 2),
            "error_category": error_category(status_code, exc),
            "http_method": method,
            "http_route": route,
            "status_code": status_code,
            "user_id": context.get("user_id"),
            "project_id": str(project_id) if project_id else None,
            "task_id": str(path_params["task_id"])
            if path_params.get("task_id")
            else None,
            "trace_id": context.get("trace_id"),
            "span_id": context.get("span_id"),
            "exc_type": type(exc).__name__ if exc is not None else None,
        }
        logger.log(
            level,
            "%s %s -> %d",
            method,
            route,
            status_code,
            extra={k: v for k, v in fields.items() if v is not None},
        )
