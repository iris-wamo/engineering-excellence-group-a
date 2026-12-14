from __future__ import annotations

import io
import json
import logging

import pytest

from app.observability.structured_logging import (
    HANDLER_NAME,
    REDACTED,
    JsonFormatter,
    bind_log_context,
    configure_logging,
    log_context,
    redact,
)

FAKE_JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJzdWIiOiJ1c2VyLTEyMyJ9.c2lnbmF0dXJlLXNlY3JldA"
)


@pytest.fixture
def json_logger() -> tuple[logging.Logger, io.StringIO]:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter(service="test"))
    logger = logging.getLogger("tests.structured_logging")
    logger.handlers = [handler]
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    return logger, stream


def _lines(stream: io.StringIO) -> list[dict]:
    return [json.loads(line) for line in stream.getvalue().splitlines()]


def test_log_line_is_json_with_core_and_event_fields(json_logger):
    logger, stream = json_logger

    with log_context(request_id="req-1"):
        bind_log_context(user_id="user-1", project_id="project-1")
        logger.info(
            "updated task",
            extra={
                "operation": "PATCH /tasks/{task_id}",
                "outcome": "success",
                "duration_ms": 12.5,
                "error_category": None,
            },
        )
    logger.warning("outside any request")

    first, second = _lines(stream)
    assert first["timestamp"].endswith("Z")
    assert first["level"] == "INFO"
    assert first["logger"] == "tests.structured_logging"
    assert first["service"] == "test"
    assert first["message"] == "updated task"
    assert first["request_id"] == "req-1"
    assert first["user_id"] == "user-1"
    assert first["project_id"] == "project-1"
    assert first["operation"] == "PATCH /tasks/{task_id}"
    assert first["outcome"] == "success"
    assert first["duration_ms"] == 12.5
    assert "error_category" not in first

    assert second["request_id"] is None
    assert "user_id" not in second


def test_redacts_passwords_tokens_headers_and_payloads(json_logger):
    logger, stream = json_logger
    secrets = [
        "hunter2-password",
        "new-password-value",
        "raw-refresh-token",
        "sk-live-api-key",
        "opaque-bearer-value",
        "session-cookie-value",
        "query-token-value",
        FAKE_JWT,
        "exception-password",
    ]

    try:
        raise ValueError("login failed for password=exception-password")
    except ValueError:
        logger.exception(
            "auth header was Bearer opaque-bearer-value, url /ws?token=query-token-value, "
            "token %s",
            FAKE_JWT,
            extra={
                "password": "hunter2-password",
                "headers": {
                    "Authorization": "Bearer opaque-bearer-value",
                    "Cookie": "session=session-cookie-value",
                    "Accept": "application/json",
                },
                "payload": {
                    "email": "someone@example.com",
                    "new_password": "new-password-value",
                    "nested": [{"refresh_token": "raw-refresh-token"}],
                },
                "api_key": "sk-live-api-key",
            },
        )

    output = stream.getvalue()
    for secret in secrets:
        assert secret not in output, secret

    (line,) = _lines(stream)
    assert line["password"] == REDACTED
    assert line["headers"]["Authorization"] == REDACTED
    assert line["headers"]["Cookie"] == REDACTED
    assert line["headers"]["Accept"] == "application/json"
    assert line["payload"]["email"] == "someone@example.com"
    assert line["payload"]["new_password"] == REDACTED
    assert line["payload"]["nested"][0]["refresh_token"] == REDACTED
    assert "Bearer [REDACTED]" in line["message"]
    assert "token=[REDACTED]" in line["message"]
    assert line["exc_type"] == "ValueError"
    assert "password=[REDACTED]" in line["exc_info"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Authorization: Bearer abc.def", "Authorization: [REDACTED]"),
        ('{"password": "pw"}', '{"password": [REDACTED]}'),
        ("GET /ws/projects/1?token=abc&x=1", "GET /ws/projects/1?token=[REDACTED]&x=1"),
        ("no secrets here", "no secrets here"),
    ],
)
def test_redact_text_patterns(text, expected):
    assert redact(text) == expected


def test_configure_logging_is_idempotent_and_json():
    root = logging.getLogger()
    previous_level = root.level
    try:
        configure_logging(service="api", level="INFO")
        configure_logging(service="api", level="INFO")
        ours = [h for h in root.handlers if h.get_name() == HANDLER_NAME]
        assert len(ours) == 1
        assert isinstance(ours[0].formatter, JsonFormatter)
        assert logging.getLogger("uvicorn.error").handlers == []
        assert logging.getLogger("uvicorn.error").propagate is True
        assert logging.getLogger("uvicorn.access").level == logging.WARNING
    finally:
        root.setLevel(previous_level)


def test_log_lines_inside_a_span_carry_trace_and_span_ids(json_logger):
    from opentelemetry.sdk.trace import TracerProvider

    logger, stream = json_logger
    tracer = TracerProvider().get_tracer("tests")

    with tracer.start_as_current_span("work") as span:
        logger.info("inside span")
    logger.info("outside span")

    inside, outside = _lines(stream)
    context = span.get_span_context()
    assert inside["trace_id"] == format(context.trace_id, "032x")
    assert inside["span_id"] == format(context.span_id, "016x")
    assert "trace_id" not in outside
