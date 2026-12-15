from __future__ import annotations

import importlib
import json
import logging
import pkgutil

import pytest

import app
import app.main
from app.observability.structured_logging import JsonFormatter


def _import_all_app_modules() -> None:
    for module in pkgutil.walk_packages(app.__path__, prefix="app."):
        importlib.import_module(module.name)


def _output_handlers(logger: logging.Logger) -> list[logging.Handler]:
    handlers: list[logging.Handler] = []
    current: logging.Logger | None = logger
    while current is not None:
        handlers.extend(
            handler
            for handler in current.handlers
            if not type(handler).__module__.startswith("_pytest")
        )
        if not current.propagate:
            break
        current = current.parent
    return handlers


def _taskflow_loggers() -> list[logging.Logger]:
    _import_all_app_modules()
    names = sorted(
        name
        for name in logging.Logger.manager.loggerDict
        if name == "taskflow" or name.startswith("taskflow.")
    )
    return [logging.getLogger(name) for name in names]


def test_every_taskflow_logger_writes_exactly_one_json_line():
    loggers = _taskflow_loggers()
    assert {"taskflow.summary_cache", "taskflow.events"} <= {
        logger.name for logger in loggers
    }

    for logger in loggers:
        handlers = _output_handlers(logger)
        assert len(handlers) == 1, f"{logger.name} writes through {handlers}"
        (handler,) = handlers
        assert isinstance(handler.formatter, JsonFormatter), logger.name
        record = logger.makeRecord(
            logger.name, logging.INFO, __file__, 1, "check %s", ("ok",), None
        )
        line = json.loads(handler.format(record))
        assert line["logger"] == logger.name
        assert line["message"] == "check ok"


@pytest.mark.parametrize("name", ["taskflow.summary_cache", "taskflow.events"])
def test_cache_and_event_logs_are_not_printed_twice(name, capsys):
    root = logging.getLogger()
    previous = root.level
    root.setLevel(logging.INFO)
    try:
        logging.getLogger(name).warning("redis unavailable for %s", "summary")
    finally:
        root.setLevel(previous)

    captured = capsys.readouterr()
    lines = [line for line in captured.out.splitlines() if "redis unavailable" in line]
    assert len(lines) == 1
    assert json.loads(lines[0])["level"] == "WARNING"
    assert "redis unavailable" not in captured.err
