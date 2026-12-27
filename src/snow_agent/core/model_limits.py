"""Classify provider quota signals without exposing response bodies or headers."""

from __future__ import annotations

import math
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit

# The DashScope Coding Plan FAQ documents the window messages and UTC+8 resets.
_DASHSCOPE_HOSTS = {"coding.dashscope.aliyuncs.com", "coding-intl.dashscope.aliyuncs.com"}
_QUOTA = re.compile(r"\b(hour|week|month|concurrency|usage) allocated quota exceeded\b")
_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ms|s|m|h|d)")
_DURATION_UNITS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400}
_HARD_CODES = {
    "insufficient_quota", "billing_hard_limit_reached", "out_of_credits",
    "credit_balance_exhausted", "organization_spend_limit_exceeded", "insufficient_balance",
}
_BALANCE = (
    "credit balance is too low",
    "exceeded your current quota, please check your plan and billing details",
    "billing hard limit has been reached",
    "余额不足", "积分不足", "insufficient credits", "insufficient balance",
)
_DASHSCOPE_GENERAL = {
    "dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com", "dashscope-us.aliyuncs.com",
}
_DASHSCOPE_RPM = {"throttling.ratequota", "limitrequests", "limit_requests"}
_DASHSCOPE_TPM = {"throttling.allocationquota", "insufficient_quota"}
_PLAN_LIMIT = re.compile(r"已达到\s*token\s+plan\s*用量上限")
_FIVE_HOURS = 5 * 3600
_FIVE_HOUR_LIMIT = re.compile(
    r"(?<![\d.])5[\s-]*(?:hours?|hrs?|h)\b(?:\s+(?:rolling|usage|token|request|rate|window))*"
    r"[\s-]+(?:limit|quota|cap)\b|(?<![\d.])5\s*小时(?:内|的|滚动|窗口|用量|使用|请求|调用)*"
    r"(?:额度|限额|配额|上限)"
)
_EXHAUSTED = re.compile(r"\b(?:exceeded|reached|exhausted|hit|used up)\b|达到|用尽|耗尽|用完|超出|超过|触发")
_MINUTE_SIGNALS = {
    "requests": ("requests per min", "(rpm)"),
    "tokens": ("tokens per min", "(tpm)"),
    "input-tokens": ("input tokens per min", "(itpm)"),
    "output-tokens": ("output tokens per min", "(otpm)"),
    "project-tokens": (),
}
_HORIZON = datetime(9999, 1, 1, tzinfo=timezone.utc).timestamp()


@dataclass(frozen=True)
class LimitSignal:
    kind: str
    retry_at: float | None = None
    windows: tuple[str, ...] = ()
    estimated: bool = False


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _timestamp(value: Any) -> float | None:
    direct = _number(value)
    if direct is not None:
        return direct if direct < _HORIZON else None
    if isinstance(value, str):
        try:
            date = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        if date.tzinfo is not None:
            return date.timestamp()
    return None


def _retry_after(headers: Mapping[str, str], now: float) -> float | None:
    candidates = []
    seconds = _number(headers.get("retry-after"))
    millis = _number(headers.get("retry-after-ms"))
    if seconds is not None:
        candidates.append(now + seconds)
    elif headers.get("retry-after"):
        try:
            date = parsedate_to_datetime(headers["retry-after"])
            if date.tzinfo is not None:
                candidates.append(date.timestamp())
        except (ValueError, TypeError, OverflowError):
            pass
    if millis is not None:
        candidates.append(now + millis / 1000)
    return max((t for t in candidates if now <= t < _HORIZON), default=None)


def _duration(text: str) -> float | None:
    matches = list(_DURATION_PART.finditer(text))
    if not matches or "".join(match[0] for match in matches) != text:
        return None
    return _number(sum(float(match[1]) * _DURATION_UNITS[match[2]] for match in matches))


def _reset_header(headers: Mapping[str, str], dimension: str, now: float) -> float | None:
    openai = headers.get(f"x-ratelimit-reset-{dimension}", "")
    seconds = _duration(openai)
    if seconds is not None and now + seconds < _HORIZON:
        return now + seconds
    return _timestamp(headers.get(f"anthropic-ratelimit-{dimension}-reset"))


def _strings(error: Mapping[str, Any], key: str) -> str:
    value = error.get(key)
    return value.lower() if isinstance(value, str) else ""


def _error_objects(body: Any) -> list[Mapping[str, Any]]:
    if not isinstance(body, Mapping):
        return []
    error = body.get("error", body)
    if not isinstance(error, Mapping):
        return []
    details = error.get("details")
    errors = body.get("errors", error.get("errors"))
    errors = errors if isinstance(errors, list) else []
    return [
        error,
        *([details] if isinstance(details, Mapping) else []),
        *[item for item in errors if isinstance(item, Mapping)],
    ]


def _coding_plan(
    errors: list[Mapping[str, Any]], retry_at: float | None, now: float
) -> LimitSignal | None:
    windows: dict[str, float | None] = {}
    for error in errors:
        for field in ("message", "code", "type", "error_code", "window"):
            label = _strings(error, field)
            found = _QUOTA.findall(label)
            if field == "window" and label in {"hour", "week", "month"}:
                found = [label]
            reset = _timestamp(error.get("reset_at"))
            for window in found:
                if window in {"hour", "week", "month"}:
                    previous = windows.get(window)
                    windows[window] = max(
                        (t for t in (previous, reset) if t is not None and t >= now),
                        default=None,
                    )
    if not windows:
        return None
    china_now = datetime.fromtimestamp(now, timezone(timedelta(hours=8)))
    next_monday = (china_now + timedelta(days=7 - china_now.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    fallback = {"hour": now + _FIVE_HOURS, "week": next_monday.timestamp(), "month": None}
    # An aggregate Retry-After applies to the rejected request. Explicit
    # window deadlines can be later. Use fallbacks only without either signal.
    deadlines = [
        reset if reset is not None else (retry_at if retry_at is not None else fallback[window])
        for window, reset in windows.items()
    ]
    retry = None
    if None not in deadlines:
        retry = max(t for t in (*deadlines, retry_at) if t is not None)
    estimated = retry_at is None and any(reset is None for reset in windows.values())
    return LimitSignal("window", retry, tuple(sorted(windows)), estimated=estimated)


def _quota_timing(
    errors: list[Mapping[str, Any]], headers: Mapping[str, str], retry_at: float | None, now: float
) -> tuple[bool, float | None]:
    """Use explicit exhausted windows only. A long wait alone cannot identify a plan."""
    five_hour = headers.get("anthropic-ratelimit-unified-5h-status") == "rejected"
    resets = [retry_at]
    reset = headers.get("x-ratelimit-reset", "")
    duration = _duration(reset)
    resets.append(now + duration if duration is not None else _timestamp(reset))
    if five_hour:
        resets.append(_timestamp(headers.get("anthropic-ratelimit-unified-5h-reset")))
    for name in ("primary", "secondary"):
        prefix = f"x-codex-{name}-"
        if (_number(headers.get(prefix + "used-percent")) or 0) >= 100:
            five_hour |= _number(headers.get(prefix + "window-minutes")) == 300
            resets.append(_timestamp(headers.get(prefix + "reset-at")))
    for item in errors:
        message = _strings(item, "message")
        five_hour |= (
            _number(item.get("limit_window_minutes")) == 300
            or _strings(item, "window") == "5h"
            or any(
                _FIVE_HOUR_LIMIT.search(clause) and _EXHAUSTED.search(clause)
                for clause in re.split(r"[。！？;；\n]|\.\s+", message)
            )
        )
        resets.extend(_timestamp(item.get(key)) for key in ("reset_at", "resets_at"))
        seconds = _number(item.get("resets_in_seconds"))
        if seconds is not None:
            resets.append(now + seconds)
    deadline = max((t for t in resets if t is not None and now < t < _HORIZON), default=None)
    return five_hour, deadline


def classify_limit(
    *,
    base_url: str,
    status: int | None,
    body: Any,
    headers: Mapping[str, str],
    now: float | None = None,
) -> LimitSignal | None:
    now = time.time() if now is None else now
    headers = {name.lower(): value for name, value in headers.items()}
    errors = _error_objects(body)
    codes = {_strings(item, key) for item in errors for key in ("code", "type", "error_code")}
    message = " ".join(_strings(item, "message") for item in errors)
    retry_at = _retry_after(headers, now)
    if "enforced_spend_limit_reached" in codes:
        today = datetime.fromtimestamp(now, timezone.utc)
        next_month = (today.replace(day=28) + timedelta(days=4)).replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        )
        return LimitSignal("window", max(next_month.timestamp(), retry_at or now), ("month",))
    specified_budget = any(
        _strings(item, "message").startswith(
            ("you have reached your specified api usage limits",
             "you have reached your specified workspace api usage limits")
        )
        for item in errors
    )
    if specified_budget:
        match = re.search(r"(\d{4}-\d{2}-\d{2}) at (\d{2}:\d{2}) utc\b", message)
        reset = _timestamp(f"{match[1]}T{match[2]}:00Z") if match else None
        if reset is not None and reset >= now:
            return LimitSignal("window", max(reset, retry_at or now), ("month",))
    host = urlsplit(base_url).hostname
    dashscope = host in _DASHSCOPE_GENERAL or host in _DASHSCOPE_HOSTS
    if host in _DASHSCOPE_HOSTS and status not in (401, 403):
        plan = _coding_plan(errors, retry_at, now)
        if plan is not None:
            return plan
        if any(label in message for label in ("usage allocated", "concurrency allocated")):
            # The named plan windows above have already been handled. Usage
            # and concurrency messages do not identify a reset window.
            return LimitSignal("unknown", retry_at)
    free_quota = "allocationquota.freetieronly" in codes or "free allocated quota exceeded" in message
    if dashscope and free_quota:
        return LimitSignal("budget")
    if dashscope and codes & _DASHSCOPE_RPM:
        return LimitSignal("minute", retry_at or _reset_header(headers, "requests", now))
    if host in _DASHSCOPE_GENERAL and codes & _DASHSCOPE_TPM:
        return LimitSignal("minute", retry_at or _reset_header(headers, "tokens", now))
    if codes & _HARD_CODES or specified_budget or any(s in message for s in _BALANCE):
        return LimitSignal("budget")
    if status != 429 and not codes & {"rate_limit_error", "rate_limit_exceeded"}:
        return None
    if status == 429:
        five_hour, retry_at = _quota_timing(errors, headers, retry_at, now)
        if five_hour:
            return LimitSignal(
                "window", retry_at or now + _FIVE_HOURS, ("5h",), estimated=retry_at is None
            )
        if (
            retry_at is None and _PLAN_LIMIT.search(message)
            and ("rate_limit_error" in codes or "购买积分" in message)
            and not any(
                name.startswith(("ratelimit-", "x-ratelimit-", "anthropic-ratelimit-"))
                and "reset" in name for name in headers
            )
        ):
            return LimitSignal("budget")
    dimensions = [
        name for name, signals in _MINUTE_SIGNALS.items()
        if any(signal in message for signal in signals)
        or _number(headers.get(f"x-ratelimit-remaining-{name}")) == 0
        or _number(headers.get(f"anthropic-ratelimit-{name}-remaining")) == 0
    ]
    if "tokens" in dimensions and {"input-tokens", "output-tokens"}.intersection(dimensions):
        dimensions.remove("tokens")  # Anthropic's generic headers repeat one token dimension.
    # OpenAI uses remaining-requests; Anthropic uses requests-remaining.
    if retry_at is None:
        resets = [_reset_header(headers, name, now) for name in dimensions]
        if resets and all(t is not None and t >= now for t in resets):
            retry_at = max(resets)
    return LimitSignal("minute" if dimensions else "unknown", retry_at)
