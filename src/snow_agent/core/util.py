"""Small shared helpers."""

from __future__ import annotations

import os
import re
import secrets
import subprocess
import time

from . import platform_proc as pp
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


def parse_int(text: str | None, *, default: int, name: str) -> int:
    """Parse a positive integer option value or fail with invalid_option_value."""
    if text is None:
        return default
    try:
        return int(text)
    except ValueError as err:
        raise SnowError(
            "invalid_option_value",
            f"The {name} value must be an integer, got {text!r}.",
            next_steps=(f"Pass a plain integer, e.g. {name} 20.",),
        ) from err


class Stopwatch:
    """Monotonic timer for duration reporting."""

    def __init__(self) -> None:
        self._start = time.monotonic()

    def elapsed_ms(self) -> int:
        return int((time.monotonic() - self._start) * 1000)


_PS_STABLE_ENV = {"LC_ALL": "C", "LANG": "C"}

# ps renders lstart in the caller's locale, so the same second on the same
# machine reads differently across locales (e.g. C: "Wed Nov 18 14:13:23
# 2026", zh_CN: "三 11月/18 14:13:23 2026", ja_JP: "水 11/18 14:13:23 2026").
# Records written before the C-locale forcing below may hold any of these
# forms, so identity comparison normalises both sides to a timestamp tuple
# instead of comparing raw text.
_EN_PS_TIME_RE = re.compile(
    r"^(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)\s+"
    r"(?P<month>Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
    r"\s+(?P<day>\d{1,2})\s+(?P<hour>\d{1,2}):(?P<minute>\d{2}):(?P<second>\d{2})\s+"
    r"(?P<year>\d{4})$"
)
_EN_PS_MONTHS = {
    "Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
    "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12,
}
# zh (11月/18), ja and ko (11/18); weekday glyphs differ per language.
_CJK_PS_TIME_RE = re.compile(
    r"^(?:周|星期)?[一二三四五六日天月火水木金土日월화수목금토일]\s+"
    r"(?P<month>\d{1,2})月?/(?P<day>\d{1,2})\s+"
    r"(?P<hour>\d{1,2}):(?P<minute>\d{2}):(?P<second>\d{2})\s+"
    r"(?P<year>\d{4})$"
)


def _parse_ps_start_time(text: str) -> tuple[int, int, int, int, int, int] | None:
    """(year, month, day, hour, minute, second) from ps lstart text, or None.

    Deliberately not strptime: its %a/%b are locale-aware in Python too and
    would reintroduce the very dependence this comparison removes.
    """
    text = text.strip()
    match = _EN_PS_TIME_RE.match(text)
    if match is not None:
        return (
            int(match.group("year")),
            _EN_PS_MONTHS[match.group("month")],
            int(match.group("day")),
            int(match.group("hour")),
            int(match.group("minute")),
            int(match.group("second")),
        )
    match = _CJK_PS_TIME_RE.match(text)
    if match is None:
        return None
    return (
        int(match.group("year")),
        int(match.group("month")),
        int(match.group("day")),
        int(match.group("hour")),
        int(match.group("minute")),
        int(match.group("second")),
    )


def _ps_lstart(pid: int, env: dict[str, str] | None) -> str | None:
    try:
        proc = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=10,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def process_start_time(pid: int) -> str | None:
    """The kernel-reported start time of a pid, for identity comparison.

    A recycled pid reports a different start time, so "pid exists" never
    proves "the same process is alive". The read is pinned to the C locale,
    so the returned text - and everything persisted from it - stays stable
    no matter which locale the caller runs under.
    """
    if pp.WINDOWS:
        return pp.windows_start_time(pid)
    return _ps_lstart(pid, {**os.environ, **_PS_STABLE_ENV})


def _native_start_time(pid: int) -> str | None:
    """lstart text as the caller's own locale renders it (legacy matching)."""
    return _ps_lstart(pid, None)


def process_alive(pid: int | None, started_at: str | None = None) -> bool:
    """True only when the pid exists and matches the recorded start time."""
    if not pid:
        return False
    start = process_start_time(pid)
    if start is None:
        return False
    if not started_at:
        return True
    if pp.WINDOWS:
        return start == started_at
    recorded = _parse_ps_start_time(started_at)
    current = _parse_ps_start_time(start)
    if recorded is not None and current is not None:
        return recorded == current
    # A record in some other locale's format can only be matched the way the
    # build that wrote it did: raw text against the same-locale ps output.
    # Identity strength is unchanged - a recycled pid still reports a
    # different second.
    native = _native_start_time(pid)
    return native == started_at or start == started_at


def group_alive(pgid: int) -> bool:
    """Whether any process still exists in a process group."""
    if pp.WINDOWS:
        return process_alive(pgid)
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True
