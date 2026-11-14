"""Small shared helpers."""

from __future__ import annotations

import re
import secrets
import time

from .errors import SnowError

_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smh]?)\s*$", re.IGNORECASE)
_DURATION_UNITS = {"": 1.0, "s": 1.0, "m": 60.0, "h": 3600.0}

CORRELATION_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def parse_duration(text: str) -> float:
    """Parse ``30s`` / ``5m`` / ``1h`` / ``90`` (seconds) into seconds."""
    match = _DURATION_RE.match(text)
    if match is None:
        raise SnowError(
            "invalid_duration",
            f"Invalid duration {text!r}; expected forms like 30s, 5m, 1h"
            " or a bare number of seconds.",
            next_steps=(
                "Use --timeout 30s for thirty seconds, or --timeout 90 for ninety seconds.",
            ),
        )
    value = float(match.group(1)) * _DURATION_UNITS[match.group(2).lower()]
    if value <= 0:
        raise SnowError(
            "invalid_duration",
            "The duration must be greater than zero.",
            next_steps=(
                "Use --timeout 30s for thirty seconds, or --timeout 90 for ninety seconds.",
            ),
        )
    return value


def new_correlation_id() -> str:
    """Random 128-bit correlation id used in control records and diagnostics."""
    return secrets.token_hex(16)


class Stopwatch:
    """Monotonic timer for duration reporting."""

    def __init__(self) -> None:
        self._start = time.monotonic()

    def elapsed_ms(self) -> int:
        return int((time.monotonic() - self._start) * 1000)
