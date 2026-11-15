"""Small shared helpers."""

from __future__ import annotations

import os
import re
import secrets
import subprocess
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


def process_start_time(pid: int) -> str | None:
    """The kernel-reported start time of a pid, for identity comparison.

    A recycled pid reports a different start time, so "pid exists" never
    proves "the same process is alive".
    """
    try:
        proc = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def process_alive(pid: int | None, started_at: str | None = None) -> bool:
    """True only when the pid exists and matches the recorded start time."""
    if not pid:
        return False
    start = process_start_time(pid)
    if start is None:
        return False
    if started_at and start != started_at:
        return False
    return True


def group_alive(pgid: int) -> bool:
    """Whether any process still exists in a process group."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True
