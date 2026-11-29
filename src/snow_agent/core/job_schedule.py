"""Schedule expressions for automation jobs: interval and 5-field cron.

Pure standard library. Interval durations reuse :func:`util.parse_duration`
with a 10s floor (sub-second loops would hammer the device). Cron supports
the standard five fields (minute hour day-of-month month day-of-week) with
``*``, ``*/step``, ``a-b``, ``a-b/step`` and ``a,b,c`` lists; day-of-week
accepts ``0-7`` with ``0`` and ``7`` both meaning Sunday. A ``timezone``
field is ``"local"`` (the machine's zone) or an IANA name resolved through
``zoneinfo``. Next-run computation walks minute by minute in the job's
zone (leaping whole months/days when a field cannot match) and never
catches up missed fires: callers always compute from ``now``.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from typing import Any
from zoneinfo import ZoneInfo

from .errors import SnowError
from .util import parse_duration

#: Interval jobs may not fire more often than every 10 seconds.
MIN_INTERVAL_S = 10.0

_FIELD_RANGES = (
    ("minute", 0, 59),
    ("hour", 0, 23),
    ("day of month", 1, 31),
    ("month", 1, 12),
)

_DOW_NAMES = ("day of week", 0, 7)

_CRON_RE = re.compile(r"[\d*/,a-zA-Z- ]+")
_STEP_RE = re.compile(r"^(\*|\d+)(?:-(\d+))?(?:/(\d+))?$")

_SCHEDULE_KINDS = ("interval", "cron")


def _invalid(message: str, next_steps: tuple[str, ...] = ()) -> SnowError:
    return SnowError(
        "invalid_schedule",
        message,
        next_steps=next_steps
        or (
            "Use --every <duration> (min 10s) or --cron '<5 fields>'"
            " (e.g. '*/15 * * * *').",
        ),
    )


def validate_schedule_kind(kind: Any) -> str:
    if kind not in _SCHEDULE_KINDS:
        raise _invalid(f"Unknown schedule kind {kind!r}; expected interval or cron.")
    return kind


def validate_timezone(tz_name: str | None) -> str:
    """``None``/``"local"`` stay; IANA names must resolve or fail."""
    if tz_name is None or tz_name == "local":
        return "local"
    if not isinstance(tz_name, str) or not tz_name.strip():
        raise _invalid("The timezone field must be 'local' or an IANA name.")
    try:
        ZoneInfo(tz_name)
    except Exception as err:  # noqa: BLE001 - any zoneinfo failure is user data
        raise _invalid(
            f"Unknown timezone {tz_name!r}.",
            ("Use 'local' or an IANA zone name such as 'Asia/Shanghai'.",),
        ) from err
    return tz_name


def validate_interval(expr: Any) -> float:
    """An interval duration string or number, floored at 10 seconds."""
    if isinstance(expr, bool) or not isinstance(expr, (int, float, str)):
        raise _invalid(f"Interval must be a duration string, got {expr!r}.")
    try:
        seconds = float(parse_duration(str(expr)))
    except SnowError as err:
        raise _invalid(
            f"Invalid interval {expr!r}: {err.message}", err.next_steps
        ) from err
    if seconds < MIN_INTERVAL_S:
        raise _invalid(
            f"Interval {expr!r} is below the {MIN_INTERVAL_S:g}s minimum.",
            ("Pick an interval of at least 10 seconds.",),
        )
    return seconds


def _parse_field(field: str, name: str, low: int, high: int) -> frozenset[int]:
    """One cron field into a set of ints; ``7`` in day-of-week means Sunday."""
    values: set[int] = set()
    for piece in field.split(","):
        piece = piece.strip()
        match = _STEP_RE.match(piece)
        if match is None:
            raise _invalid(f"Invalid {name} field {field!r}.")
        base, end, step_text = match.groups()
        step = int(step_text) if step_text else 1
        if step <= 0:
            raise _invalid(f"Invalid {name} step {step_text!r} in {field!r}.")
        if base == "*":
            start, stop = low, high
        else:
            start = int(base)
            stop = int(end) if end else start
        if start < low or stop > high or start > stop:
            raise _invalid(
                f"{name} value {piece!r} is out of range {low}-{high}."
            )
        values.update(range(start, stop + 1, step))
    if not values:
        raise _invalid(f"Empty {name} field {field!r}.")
    return frozenset(values)


class CronSchedule:
    """One parsed 5-field cron expression."""

    def __init__(self, expr: str) -> None:
        if not isinstance(expr, str):
            raise _invalid(f"Cron expression must be a string, got {expr!r}.")
        fields = expr.split()
        if len(fields) != 5:
            raise _invalid(
                f"Cron expression {expr!r} must have exactly 5 fields"
                " (minute hour day-of-month month day-of-week)."
            )
        self.expr = expr
        self.minutes = _parse_field(fields[0], "minute", 0, 59)
        self.hours = _parse_field(fields[1], "hour", 0, 23)
        self.days = _parse_field(fields[2], "day of month", 1, 31)
        self.months = _parse_field(fields[3], "month", 1, 12)
        dows = _parse_field(fields[4], *_DOW_NAMES)
        self.dow = frozenset(0 if value == 7 else value for value in dows)

    def next_after(self, after_utc: datetime, tz_name: str = "local") -> datetime:
        """The next fire time strictly after ``after_utc`` (returned in UTC).

        Walks wall-clock minutes in the job's zone, leaping whole months /
        days / hours when a field cannot match; wall-clock jumps are naive
        (DST-nonexistent minutes simply never fire, like most cron daemons).
        The search is bounded at five years ahead (day-of-week cycles every
        28 years at most; any expression that cannot fire within five years
        is treated as invalid).
        """
        zone = _zone(tz_name)
        cursor = after_utc.astimezone(zone).replace(second=0, microsecond=0)
        cursor += timedelta(minutes=1)
        deadline = after_utc + timedelta(days=366 * 5)
        while True:
            if cursor.astimezone(dt_timezone.utc) > deadline:
                raise _invalid(
                    f"Cron expression {self.expr!r} never fires within five years.",
                )
            if cursor.month not in self.months:
                year, month = (
                    (cursor.year + 1, 1) if cursor.month == 12 else (cursor.year, cursor.month + 1)
                )
                cursor = cursor.replace(
                    year=year, month=month, day=1, hour=0, minute=0
                )
                continue
            # Cron day-of-week: 0=Sunday; Python weekday(): 0=Monday.
            if cursor.day not in self.days or (cursor.weekday() + 1) % 7 not in self.dow:
                cursor = (cursor + timedelta(days=1)).replace(hour=0, minute=0)
                continue
            if cursor.hour not in self.hours:
                nxt = next((h for h in sorted(self.hours) if h > cursor.hour), None)
                if nxt is None:
                    cursor = (cursor + timedelta(days=1)).replace(hour=0, minute=0)
                    continue
                cursor = cursor.replace(hour=nxt, minute=0)
                continue
            if cursor.minute in self.minutes:
                return cursor.astimezone(dt_timezone.utc)
            nxt = next((m for m in sorted(self.minutes) if m > cursor.minute), None)
            if nxt is None:
                cursor = (cursor + timedelta(hours=1)).replace(minute=0)
                continue
            return cursor.replace(minute=nxt).astimezone(dt_timezone.utc)


def _zone(tz_name: str) -> Any:
    if tz_name == "local":
        return datetime.now().astimezone().tzinfo
    return ZoneInfo(tz_name)


def validate_cron(expr: Any) -> CronSchedule:
    if isinstance(expr, str) and _CRON_RE.fullmatch(expr) is None:
        raise _invalid(f"Cron expression {expr!r} has invalid characters.")
    return CronSchedule(expr)


def next_cron_time(expr: str, after_utc: datetime, tz_name: str = "local") -> datetime:
    return CronSchedule(expr).next_after(after_utc, tz_name)


def compute_next_run(
    kind: str, expr: str, tz_name: str | None, after_utc: datetime
) -> datetime:
    """The next fire time for either schedule kind (UTC, minute precision for cron)."""
    validate_schedule_kind(kind)
    if kind == "interval":
        seconds = validate_interval(expr)
        return after_utc + timedelta(seconds=seconds)
    validate_timezone(tz_name)
    return CronSchedule(expr).next_after(after_utc, tz_name)


def schedule_label(kind: str, expr: str, tz_name: str | None) -> str:
    """A compact human label: ``every 5m`` / ``cron '*/15 * * * *' (local)``."""
    if kind == "interval":
        return f"every {expr}"
    zone = f" ({tz_name})" if tz_name and tz_name != "local" else ""
    return f"cron '{expr}'{zone}"
