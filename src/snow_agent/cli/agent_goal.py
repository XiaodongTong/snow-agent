"""``agent run --goal`` option validation and output rendering.

Keeps :mod:`snow_agent.cli.app` thin: the task/goal mode split, the goal
option parsing (repeatable ``--check``, integer and duration budgets, the
``--no-review`` / ``--check`` combination rule) and the text/JSON rendering
of the goal result live here.
"""

from __future__ import annotations

import sys
from typing import Any

from ..core.agent_goal import (
    MAX_CHECK_TIMEOUT,
    MAX_DURATION_SECONDS,
    MAX_ROUNDS_LIMIT,
    MAX_STALLS_LIMIT,
    MIN_CHECK_TIMEOUT,
    MIN_DURATION_SECONDS,
    GoalBudget,
    GoalCriteria,
    validate_goal_spec,
)
from ..core.errors import SnowError
from ..core.util import parse_duration
from .parser import ParsedInvocation
from .render import emit_json, success_envelope

#: Options that only make sense with --goal; using them with --task fails.
GOAL_ONLY_FLAGS = (
    "--check",
    "--no-review",
    "--max-rounds",
    "--max-stalls",
    "--max-duration",
    "--check-timeout",
    "--reviewer-model",
)


def split_agent_run_mode(parsed: ParsedInvocation) -> str:
    """``"task"`` or ``"goal"``; raises ``invalid_arguments`` on conflicts."""
    if "--task" in parsed.options and "--task-stdin" in parsed.options:
        raise SnowError(
            "invalid_arguments", "Use either --task or --task-stdin.",
            next_steps=("Choose a single source for the task text.",),
        )
    has_task = "--task" in parsed.options or "--task-stdin" in parsed.options
    has_goal = "--goal" in parsed.options
    goal_only = [
        flag
        for flag in GOAL_ONLY_FLAGS
        if flag in parsed.options or flag in parsed.multi_options
    ]
    if has_task and (has_goal or goal_only):
        raise SnowError(
            "invalid_arguments",
            "--task and --goal are mutually exclusive.",
            next_steps=(
                "Use --task for exactly one turn, or --goal with the goal"
                " options (--check, --no-review, --max-rounds, --max-stalls,"
                " --max-duration, --check-timeout, --reviewer-model).",
            ),
        )
    if has_task:
        return "task"
    if has_goal:
        return "goal"
    if not goal_only and ("--session" in parsed.options or parsed.options.get("--continue")):
        return "task"
    raise SnowError(
        "invalid_arguments",
        "Provide --task TEXT for one turn or --goal TEXT for an iterative goal loop.",
        next_steps=(
            "Run 'snow-agent agent run --help' for usage and examples.",
        ),
    )


def _bounded_int(
    parsed: ParsedInvocation, flag: str, low: int, high: int, default: int
) -> int:
    raw = parsed.options.get(flag)
    if raw is None:
        return default
    try:
        value = int(str(raw))
    except (TypeError, ValueError):
        value = None
    if value is None or not low <= value <= high:
        raise SnowError(
            "invalid_arguments",
            f"The {flag} value must be an integer between {low} and {high},"
            f" got {raw!r}.",
            next_steps=(f"Use '{flag} {low}' or a higher value up to {high}.",),
        )
    return value


def _duration_seconds(parsed: ParsedInvocation) -> float:
    """``--max-duration`` in seconds; malformed or out-of-range values fail."""
    raw = str(parsed.options.get("--max-duration") or "30m")
    try:
        seconds = parse_duration(raw)
    except SnowError:
        seconds = None
    if seconds is None or not MIN_DURATION_SECONDS <= seconds <= MAX_DURATION_SECONDS:
        raise SnowError(
            "invalid_arguments",
            f"The --max-duration value must be between {MIN_DURATION_SECONDS:g}s and"
            f" {MAX_DURATION_SECONDS:g}s (got {raw!r}).",
            next_steps=("Use --max-duration 10m, 1h or a bare number of seconds.",),
        )
    return seconds


def parse_goal_options(parsed: ParsedInvocation) -> tuple[str, GoalCriteria, GoalBudget]:
    """The validated (objective, criteria, budget) triple for --goal."""
    objective = str(parsed.options.get("--goal") or "")
    checks = tuple(parsed.multi_options.get("--check", ()))
    criteria = GoalCriteria(
        checks=checks,
        reviewer=not bool(parsed.options.get("--no-review")),
        reviewer_model_id=parsed.options.get("--reviewer-model"),
    )
    budget = GoalBudget(
        max_rounds=_bounded_int(parsed, "--max-rounds", 1, MAX_ROUNDS_LIMIT, 8),
        max_stalls=_bounded_int(parsed, "--max-stalls", 1, MAX_STALLS_LIMIT, 2),
        max_duration_seconds=_duration_seconds(parsed),
        check_timeout_seconds=_bounded_int(
            parsed, "--check-timeout", MIN_CHECK_TIMEOUT, MAX_CHECK_TIMEOUT, 120
        ),
    )
    validate_goal_spec(criteria, budget)
    return objective, criteria, budget


def run_goal_command(parsed: ParsedInvocation) -> int:
    """Dispatch the validated goal invocation; returns the exit code."""
    from ..core import services

    objective, criteria, budget = parse_goal_options(parsed)
    result = services.agent_run_goal(
        objective,
        criteria=criteria,
        budget=budget,
        config_path=parsed.options.get("--config"),
        model_id=parsed.options.get("--model"),
        reasoning=parsed.options.get("--reasoning"),
        cwd=parsed.options.get("--cwd"),
        session_id=parsed.options.get("--session"),
        continue_latest=bool(parsed.options.get("--continue")),
        report_recovery=lambda message: print(message, file=sys.stderr, flush=True),
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    _render_goal_result(result)
    return 0


def _render_goal_result(result: dict[str, Any]) -> None:
    print(result["reply"])
    goal = result["goal"]
    elapsed = goal["elapsed_seconds"]
    print(
        f"goal: {goal['status']} ({goal['rounds_completed']}/{goal['max_rounds']}"
        f" rounds, {elapsed:.0f}s)"
    )
    for index, check in enumerate(goal["checks"], 1):
        label = "timed out" if check["timed_out"] else f"exit {check['exit_code']}"
        print(
            f"check [{index}/{len(goal['checks'])}] {'ok' if check['passed'] else 'failed'}"
            f" ({label}, {check['duration_ms']}ms): {check['command']}"
        )
    review = goal.get("review")
    if review:
        print(f"review [{review['verdict']}]: {review['summary']}")
        for gap in review["gaps"][:5]:
            print(f"  gap: {gap}")
    files = result["files"]
    if files:
        print("files:")
        for change in files:
            print(f"  {change['path']} ({change['change']})")
    else:
        print("no files changed")
    from ..core.agent_usage import format_run_usage_line

    usage_line = format_run_usage_line(result.get("usage") or {})
    if usage_line:
        print(usage_line)
    print(f"session: {result['session_id']}")
