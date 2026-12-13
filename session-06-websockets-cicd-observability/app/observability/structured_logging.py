from __future__ import annotations

import json
import logging
import re
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar, Token
from datetime import UTC, datetime
from typing import Any

from opentelemetry import trace
from taskflow_shared.logging import get_request_id

REDACTED = "[REDACTED]"

_SENSITIVE_KEY = re.compile(
    r"pass(word|wd)?|secret|token|authorization|cookie|api[_-]?key|credential"
    r"|private[_-]?key|jwt",
    re.IGNORECASE,
)

_TEXT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"(?i)(\"?(?:password|passwd|secret|api[_-]?key|authorization)\"?"
            r"\s*[:=]\s*)(?:bearer\s+)?(\"[^\"]*\"|'[^']*'|[^\s,&}]+)"
        ),
        r"\1" + REDACTED,
    ),
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]+"), r"\1 " + REDACTED),
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*"),
        REDACTED,
    ),
    (
        re.compile(r"(?i)([?&](?:access_)?token=)[^&#\s\"']*"),
        r"\1" + REDACTED,
    ),
)

_RESERVED_ATTRS = frozenset(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {
    "message",
    "asctime",
    "taskName",
    "color_message",
}

_CORE_KEYS = ("timestamp", "level", "logger", "service", "message", "request_id")

_log_context: ContextVar[dict[str, Any] | None] = ContextVar(
    "taskflow_log_context", default=None
)


def redact_text(value: str) -> str:
    for pattern, replacement in _TEXT_PATTERNS:
        value = pattern.sub(replacement, value)
    return value


def redact(value: Any, *, key: str | None = None) -> Any:
    if key is not None and _SENSITIVE_KEY.search(key):
        return REDACTED
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        return {str(k): redact(v, key=str(k)) for k, v in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [redact(item) for item in value]
    return value


@contextmanager
def log_context(**fields: Any) -> Iterator[dict[str, Any]]:
    context: dict[str, Any] = dict(fields)
    token = _log_context.set(context)
    try:
        yield context
    finally:
        _log_context.reset(token)


def push_log_context(**fields: Any) -> Token[dict[str, Any] | None]:
    return _log_context.set(dict(fields))


def pop_log_context(token: Token[dict[str, Any] | None]) -> None:
    _log_context.reset(token)


def bind_log_context(**fields: Any) -> None:
    context = _log_context.get()
    if context is None:
        _log_context.set(dict(fields))
    else:
        context.update(fields)


def current_log_context() -> dict[str, Any]:
    return dict(_log_context.get() or {})


def current_trace_ids() -> tuple[str | None, str | None]:
    context = trace.get_current_span().get_span_context()
    if not context.is_valid:
        return None, None
    return format(context.trace_id, "032x"), format(context.span_id, "016x")


def current_request_id() -> str | None:
    return get_request_id() or current_log_context().get("request_id")


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str) -> None:
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        record_request_id = getattr(record, "request_id", None)
        if record_request_id in (None, "-"):
            record_request_id = None
        entry: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
            "level": record.levelname,
            "logger": record.name,
            "service": self.service,
            "message": redact_text(record.getMessage()),
            "request_id": record_request_id or current_request_id(),
        }

        fields: dict[str, Any] = {}
        trace_id, span_id = current_trace_ids()
        fields["trace_id"] = trace_id
        fields["span_id"] = span_id
        fields.update(current_log_context())
        for key, value in vars(record).items():
            if key not in _RESERVED_ATTRS and not key.startswith("_"):
                fields[key] = value
        for key, value in fields.items():
            if key not in _CORE_KEYS and value is not None:
                entry[key] = redact(value, key=key)

        if record.exc_info:
            exc_type = record.exc_info[0]
            entry["exc_type"] = exc_type.__name__ if exc_type else None
            entry["exc_info"] = redact_text(self.formatException(record.exc_info))
        if record.stack_info:
            entry["stack_info"] = redact_text(self.formatStack(record.stack_info))
        return json.dumps(entry, default=str)


class _StdoutHandler(logging.StreamHandler):  # type: ignore[type-arg]
    def emit(self, record: logging.LogRecord) -> None:
        self.stream = sys.stdout
        super().emit(record)


HANDLER_NAME = "taskflow.json"


def configure_logging(service: str, level: str | int = "INFO") -> None:
    root = logging.getLogger()
    for handler in list(root.handlers):
        if handler.get_name() == HANDLER_NAME:
            root.removeHandler(handler)
    handler = _StdoutHandler()
    handler.set_name(HANDLER_NAME)
    handler.setFormatter(JsonFormatter(service))
    root.addHandler(handler)
    root.setLevel(level)

    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)

    for ws_handler in logging.getLogger("taskflow.websocket").handlers:
        ws_handler.setFormatter(JsonFormatter(service))
