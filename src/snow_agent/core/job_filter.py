"""Deterministic rule pre-filters for automation jobs.

A filter decides whether a collector's output triggers the follow-up
action. Six modes, all pure functions over the collector outcome; regexes
are validated at ``job add`` time so a broken pattern never reaches the
scheduler. A non-match ends the run as ``filtered`` — zero action cost.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from .errors import SnowError

FILTER_MODES = ("always", "exit_code", "stdout_nonempty", "contains", "regex", "json_path")

_COMPARE_OPS = ("exists", "nonempty", "eq", "ne", "gt", "gte", "lt", "lte")

_DEFAULT_EXPECT_EXIT = (0,)


def validate_filter(spec: Any) -> dict[str, Any]:
    """Validate and normalize one filter mapping (never mutates the input)."""
    if spec is None:
        return {"mode": "always", "expect_exit_codes": [0], "negate": False}
    if not isinstance(spec, dict):
        raise SnowError(
            "invalid_job_spec",
            f"The filter must be a mapping, got {type(spec).__name__}.",
            next_steps=("Write filter as {mode, pattern, value, op, negate, expect_exit_codes}.",),
        )
    mode = spec.get("mode", "always")
    if mode not in FILTER_MODES:
        raise SnowError(
            "invalid_job_spec",
            f"Unknown filter mode {mode!r}; expected one of: {', '.join(FILTER_MODES)}.",
            next_steps=("Pick a mode from: " + ", ".join(FILTER_MODES) + ".",),
        )
    out: dict[str, Any] = {"mode": mode, "negate": bool(spec.get("negate", False))}
    if mode in ("contains", "regex"):
        pattern = spec.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            raise SnowError(
                "invalid_job_spec",
                f"Filter mode {mode!r} requires a non-empty 'pattern' string.",
                next_steps=("Set pattern to the substring or regular expression to match.",),
            )
        if mode == "regex":
            try:
                re.compile(pattern)
            except re.error as err:
                raise SnowError(
                    "invalid_job_spec",
                    f"The filter regex {pattern!r} does not compile: {err}.",
                    next_steps=("Fix the regular expression and submit again.",),
                ) from err
        out["pattern"] = pattern
    elif mode == "json_path":
        path = spec.get("path")
        if not isinstance(path, str) or not path.strip():
            raise SnowError(
                "invalid_job_spec",
                "Filter mode 'json_path' requires a 'path' (dot/index path, e.g. items.0.count).",
                next_steps=("Set path to the JSON field to compare.",),
            )
        op = spec.get("op", "exists")
        if op not in _COMPARE_OPS:
            raise SnowError(
                "invalid_job_spec",
                f"Unknown json_path op {op!r}; expected one of: {', '.join(_COMPARE_OPS)}.",
                next_steps=("Pick an op from: " + ", ".join(_COMPARE_OPS) + ".",),
            )
        out["path"] = path
        out["op"] = op
        if op not in ("exists", "nonempty") and "value" not in spec:
            raise SnowError(
                "invalid_job_spec",
                f"json_path op {op!r} requires a 'value' to compare against.",
                next_steps=("Set value to the expected number, string or boolean.",),
            )
        out["value"] = spec.get("value")
    expect = spec.get("expect_exit_codes", list(_DEFAULT_EXPECT_EXIT))
    if not isinstance(expect, list) or not expect or not all(
        isinstance(code, int) and not isinstance(code, bool) for code in expect
    ):
        raise SnowError(
            "invalid_job_spec",
            "expect_exit_codes must be a non-empty list of integers.",
            next_steps=("Write expect_exit_codes like [0] or [0, 1].",),
        )
    out["expect_exit_codes"] = list(expect)
    return out


def evaluate_filter(
    spec: Mapping[str, Any], *, exited: bool, exit_code: int | None, stdout: str
) -> tuple[bool, str]:
    """Apply the filter; returns ``(matched, reason)``.

    Collection failure semantics: a collector that never exited (timeout /
    not started) fails collection outright; a clean exit outside
    ``expect_exit_codes`` fails collection in every mode except
    ``exit_code`` (where it is an honest non-match).
    """
    mode = spec.get("mode", "always")
    expect = set(spec.get("expect_exit_codes", (0,)))
    if not exited or exit_code is None:
        return False, "collector_did_not_exit"
    if exit_code not in expect:
        if mode == "exit_code":
            return False, "exit_code_mismatch"
        return False, "collector_exit_mismatch"
    matched, reason = _match_body(mode, spec, stdout)
    if spec.get("negate"):
        matched = not matched
        reason = "negated" if reason == "matched" else f"negated: {reason}"
    return matched, reason


def _match_body(mode: str, spec: Mapping[str, Any], stdout: str) -> tuple[bool, str]:
    if mode == "always":
        return True, "matched"
    if mode == "exit_code":
        return True, "matched"
    if mode == "stdout_nonempty":
        return (stdout.strip() != ""), "stdout_nonempty" if stdout.strip() else "stdout_empty"
    if mode == "contains":
        hit = spec["pattern"] in stdout
        return hit, "contains" if hit else "not_found"
    if mode == "regex":
        hit = re.search(spec["pattern"], stdout) is not None
        return hit, "regex" if hit else "no_regex_match"
    # json_path
    try:
        document = json.loads(stdout)
    except ValueError:
        return False, "collector_output_not_json"
    value = _resolve_path(document, spec["path"])
    matched, reason = _compare(value, spec["op"], spec.get("value"))
    return matched, f"json_path:{reason}"


def _resolve_path(document: Any, path: str) -> Any:
    """Walk a dot/integer-index path; a missing step yields ``None``."""
    current = document
    for part in path.split("."):
        part = part.strip()
        if isinstance(current, dict):
            current = current.get(part)
        elif isinstance(current, list) and part.isdigit():
            index = int(part)
            current = current[index] if index < len(current) else None
        else:
            return None
    return current


def _compare(value: Any, op: str, expected: Any) -> tuple[bool, str]:
    if op == "exists":
        return value is not None, "exists" if value is not None else "missing"
    if op == "nonempty":
        nonempty = bool(value)
        return nonempty, "nonempty" if nonempty else "empty"
    if value is None:
        return False, "missing"
    try:
        if op == "eq":
            return value == expected, "eq"
        if op == "ne":
            return value != expected, "ne"
        if isinstance(value, bool) or isinstance(expected, bool):
            return False, "type_mismatch"
        number = float(value)
        target = float(expected)
        if op == "gt":
            return number > target, "gt"
        if op == "gte":
            return number >= target, "gte"
        if op == "lt":
            return number < target, "lt"
        if op == "lte":
            return number <= target, "lte"
    except (TypeError, ValueError):
        return False, "type_mismatch"
    return False, f"unknown_op:{op}"
