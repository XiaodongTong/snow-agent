"""Minimal diagnostics logging.

Records carry only the correlation id, host alias, phase, duration and error
code - never argv, stdin, business output, credentials or raw transport
diagnostics. Logging is
silent by default; set SNOW_AGENT_LOG_LEVEL=INFO/DEBUG to enable.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_LOGGER_NAME = "snow_agent"
_SUPPRESS_EVENTS = ContextVar("snow_suppress_events", default=False)


@contextmanager
def suppress_event_logging() -> Iterator[None]:
    """Silence Snow events in this task without affecting concurrent work."""
    token = _SUPPRESS_EVENTS.set(True)
    try:
        yield
    finally:
        _SUPPRESS_EVENTS.reset(token)


class _LiveStderrHandler(logging.StreamHandler):
    """StreamHandler that resolves ``sys.stderr`` at emit time.

    Binding the stream once would keep writing to a replaced stderr (for
    example under pytest capture) and trigger Logging errors instead.
    """

    def __init__(self) -> None:
        super().__init__(sys.stderr)

    def emit(self, record: logging.LogRecord) -> None:
        self.stream = sys.stderr
        super().emit(record)


def get_logger() -> logging.Logger:
    logger = logging.getLogger(_LOGGER_NAME)
    if not logger.handlers:
        handler = _LiveStderrHandler()
        handler.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))
        logger.addHandler(handler)
        logger.propagate = False
        level = os.environ.get("SNOW_AGENT_LOG_LEVEL", "ERROR").upper()
        logger.setLevel(getattr(logging, level, logging.ERROR))
    return logger


def log_event(event: str, **fields: object) -> None:
    """Log one structured diagnostic event at INFO level."""
    if _SUPPRESS_EVENTS.get():
        return
    payload = {key: value for key, value in fields.items() if value is not None}
    get_logger().info("%s %s", event, json.dumps(payload, default=str))
