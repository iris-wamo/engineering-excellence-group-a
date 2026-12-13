import logging

from app.observability.logging import UvicornTokenRedactionFilter


def test_redacts_token_query_parameter_from_uvicorn_handshake_log() -> None:
    record = logging.LogRecord(
        "uvicorn.error",
        logging.INFO,
        "websockets_impl.py",
        270,
        '%s - "WebSocket %s" [accepted]',
        ("127.0.0.1", "/ws/projects/example?token=secret.jwt.value"),
        None,
    )

    assert UvicornTokenRedactionFilter().filter(record)
    assert "secret.jwt.value" not in record.getMessage()
    assert "[REDACTED]" in record.getMessage()


def test_preserves_handshake_log_without_token() -> None:
    record = logging.LogRecord(
        "uvicorn.error",
        logging.INFO,
        "websockets_impl.py",
        270,
        '%s - "WebSocket %s" [accepted]',
        ("127.0.0.1", "/ws/projects/example"),
        None,
    )
    original_message = record.getMessage()

    assert UvicornTokenRedactionFilter().filter(record)
    assert record.getMessage() == original_message
