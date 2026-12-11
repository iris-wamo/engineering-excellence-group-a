from __future__ import annotations

import logging
import re
from collections.abc import Mapping

_TOKEN_QUERY_PARAMETER = re.compile(r"(?i)([?&]token=)[^&#\s\"']*")


def _redact_query_token(value: str) -> str:
    return _TOKEN_QUERY_PARAMETER.sub(r"\1[REDACTED]", value)


def _redact_log_argument(value: object) -> object:
    return _redact_query_token(value) if isinstance(value, str) else value


class QueryTokenRedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = _redact_query_token(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(_redact_log_argument(arg) for arg in record.args)
        elif isinstance(record.args, Mapping):
            record.args = {
                key: _redact_log_argument(value) for key, value in record.args.items()
            }
        return True


def configure_uvicorn_query_token_redaction() -> None:
    for logger_name in ("uvicorn.access", "uvicorn.error"):
        logger = logging.getLogger(logger_name)
        if not any(
            isinstance(log_filter, QueryTokenRedactionFilter)
            for log_filter in logger.filters
        ):
            logger.addFilter(QueryTokenRedactionFilter())


def configure_taskflow_websocket_logging() -> None:
    logger = logging.getLogger("taskflow.websocket")
    logger.setLevel(logging.INFO)
    logger.propagate = False

    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.set_name("taskflow.websocket")
        handler.setFormatter(
            logging.Formatter(
                "%(levelname)s %(name)s: %(message)s "
                "ws_event=%(ws_event)s project_id=%(project_id)s "
                "close_code=%(close_code)s",
                defaults={
                    "ws_event": "-",
                    "project_id": "-",
                    "close_code": "-",
                },
            )
        )
        handler.addFilter(QueryTokenRedactionFilter())
        logger.addHandler(handler)
