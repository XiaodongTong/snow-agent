"""``/goal`` slash command parsing and goal presentation helpers.

Pure functions with no Textual dependency: the chat app stays thin by
calling :func:`run_goal_command` and rendering the status / queue helpers
directly. Option parsing follows the /goal contract: leading ``--flag``
options only (quoted values allowed), the first non-option token ends the
option scan and the remainder is taken verbatim as the objective, so text,
quotes and code snippets need no escaping. The objective and steering text
never reach logs - only the transcript, which belongs to the user.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from rich.cells import cell_len
from rich.text import Text

from ...core.agent_goal import (
    DEFAULT_CHECK_TIMEOUT_SECONDS,
    DEFAULT_MAX_DURATION_SECONDS,
    DEFAULT_MAX_ROUNDS,
    DEFAULT_MAX_STALLS,
    MAX_GOAL_CHECKS,
    GoalBudget,
    GoalCriteria,
    GoalSnapshot,
    validate_goal_spec,
)
from ...core.agent_images import prompt_tail
from ...core.agent_shell import MAX_BASH_COMMAND_CHARS
from ...core.errors import SnowError
from ...core.util import parse_duration
from .presentation import SEPARATOR, detail_rows, muted

_GOAL_USAGE = (
    "/goal [--check CMD]... [--max-rounds N] [--max-stalls N]"
    " [--max-duration DUR] [--check-timeout SEC] [--no-review] OBJECTIVE"
)

_VALUE_OPTIONS = ("check", "max-rounds", "max-stalls", "max-duration", "check-timeout")


@dataclass(frozen=True)
class GoalCommand:
    """One parsed ``/goal ...`` invocation."""

    action: str  # usage | start | status | pause | resume | clear
    objective: str = ""
    checks: tuple[str, ...] = field(default_factory=tuple)
    no_review: bool = False
    max_rounds: int | None = None
    max_stalls: int | None = None
    max_duration_seconds: float | None = None
    check_timeout_seconds: int | None = None
    steering: str = ""
    error: str | None = None


def _read_token(text: str, index: int) -> tuple[str, int]:
    """One whitespace-delimited token; double quotes group spaces."""
    if text[index] == '"':
        end = text.find('"', index + 1)
        if end == -1:
            return text[index + 1 :], len(text)
        return text[index + 1 : end], end + 1
    cursor = index
    while cursor < len(text) and text[cursor] not in " \t":
        cursor += 1
    return text[index:cursor], cursor


def _scan_options(text: str) -> tuple[dict[str, list[str]], set[str], str, str | None]:
    """Leading ``--flag`` options; returns (values, flags, rest, error)."""
    values: dict[str, list[str]] = {}
    flags: set[str] = set()
    index = 0
    size = len(text)
    while True:
        cursor = index
        while cursor < size and text[cursor] in " \t":
            cursor += 1
        if cursor >= size:
            return values, flags, "", None
        if text[cursor : cursor + 2] != "--":
            return values, flags, prompt_tail(text, cursor), None
        token, index = _read_token(text, cursor)
        if token == "--":
            return values, flags, prompt_tail(text, index), None
        name = token[2:]
        if name == "no-review":
            flags.add("--no-review")
            continue
        if name in _VALUE_OPTIONS:
            cursor = index
            while cursor < size and text[cursor] in " \t":
                cursor += 1
            if cursor >= size:
                return values, flags, "", f"option {token} needs a value"
            value, index = _read_token(text, cursor)
            values.setdefault(f"--{name}", []).append(value)
            continue
        return values, flags, "", f"unknown option {token}"


def parse_goal_command(text: str) -> GoalCommand:
    """Parse one ``/goal`` argument string into a :class:`GoalCommand`."""
    stripped = prompt_tail(text)
    if not stripped:
        return GoalCommand(action="usage")
    head = stripped.split(None, 1)[0]
    if head in ("status", "pause", "resume", "clear"):
        remainder = prompt_tail(stripped, len(head))
        if head == "resume":
            return _parse_resume(remainder)
        if remainder and head in ("status", "pause", "clear"):
            return GoalCommand(
                action=head, error=f"/goal {head} takes no arguments"
            )
        return GoalCommand(action=head)
    if head == "start":
        return _parse_start(prompt_tail(stripped, len("start")))
    return _parse_start(stripped)


def _parse_resume(text: str) -> GoalCommand:
    values, flags, rest, error = _scan_options(text)
    if error:
        return GoalCommand(action="resume", error=error)
    if flags or set(values) - {"--max-rounds", "--max-stalls", "--max-duration"}:
        return GoalCommand(
            action="resume",
            error="/goal resume accepts --max-rounds, --max-stalls and"
            " --max-duration only",
        )
    updates: dict[str, int | float] = {}
    if "--max-rounds" in values:
        try:
            updates["max_rounds"] = int(values["--max-rounds"][0])
        except ValueError:
            return GoalCommand(action="resume", error="--max-rounds must be an integer")
    if "--max-stalls" in values:
        try:
            updates["max_stalls"] = int(values["--max-stalls"][0])
        except ValueError:
            return GoalCommand(action="resume", error="--max-stalls must be an integer")
    if "--max-duration" in values:
        try:
            updates["max_duration_seconds"] = parse_duration(values["--max-duration"][0])
        except SnowError:
            return GoalCommand(
                action="resume", error="--max-duration must be like 10m, 1h or 90"
            )
    return GoalCommand(action="resume", steering=rest, **updates)  # type: ignore[arg-type]


def _parse_start(text: str) -> GoalCommand:
    values, flags, rest, error = _scan_options(text)
    if error:
        return GoalCommand(action="start", error=error)
    if rest.startswith("-"):
        return GoalCommand(
            action="start",
            error=f"unknown option {rest.split(None, 1)[0]}",
        )
    objective = prompt_tail(rest)
    checks = tuple(values.get("--check", ()))
    if not objective:
        return GoalCommand(
            action="start",
            error=f"an objective is required: {_GOAL_USAGE}",
        )
    for command in checks:
        if not command.strip():
            return GoalCommand(action="start", error="--check values must be non-empty")
        if len(command) > MAX_BASH_COMMAND_CHARS:
            return GoalCommand(
                action="start",
                error=f"a --check command exceeds the {MAX_BASH_COMMAND_CHARS}-character limit",
            )
    if len(checks) > MAX_GOAL_CHECKS:
        return GoalCommand(
            action="start",
            error=f"at most {MAX_GOAL_CHECKS} --check commands are allowed",
        )
    updates: dict[str, int | float] = {}
    try:
        if "--max-rounds" in values:
            updates["max_rounds"] = int(values["--max-rounds"][0])
        if "--max-stalls" in values:
            updates["max_stalls"] = int(values["--max-stalls"][0])
        if "--max-duration" in values:
            updates["max_duration_seconds"] = parse_duration(values["--max-duration"][0])
        if "--check-timeout" in values:
            updates["check_timeout_seconds"] = int(values["--check-timeout"][0])
    except ValueError:
        return GoalCommand(
            action="start", error="--max-rounds/--max-stalls/--check-timeout take integers"
        )
    except SnowError:
        return GoalCommand(
            action="start", error="--max-duration must be like 10m, 1h or 90"
        )
    criteria = GoalCriteria(checks=checks, reviewer="--no-review" not in flags)
    budget = GoalBudget(
        max_rounds=int(updates.get("max_rounds", DEFAULT_MAX_ROUNDS)),
        max_stalls=int(updates.get("max_stalls", DEFAULT_MAX_STALLS)),
        max_duration_seconds=float(
            updates.get("max_duration_seconds", DEFAULT_MAX_DURATION_SECONDS)
        ),
        check_timeout_seconds=int(
            updates.get("check_timeout_seconds", DEFAULT_CHECK_TIMEOUT_SECONDS)
        ),
    )
    try:
        validate_goal_spec(criteria, budget)
    except SnowError as err:
        return GoalCommand(action="start", error=err.message)
    return GoalCommand(
        action="start",
        objective=objective,
        checks=checks,
        no_review="--no-review" in flags,
        **updates,  # type: ignore[arg-type]
    )


# ---- presentation helpers ---------------------------------------------------------


def _one_line(text: str, limit: int = 60) -> str:
    first = text.splitlines()[0] if text.splitlines() else ""
    return first[:limit] + "…" if len(first) > limit else first


def _fit(variants: tuple[str, ...], width: int) -> str:
    """The widest variant that fits ``width`` columns (``0`` = unknown)."""
    if width <= 0:
        return variants[0]
    return next((text for text in variants if cell_len(text) <= width), variants[-1])


def goal_status_view(chat: Any, *, width: int = 0) -> tuple[str, str] | None:
    """The ``#status`` text/class for an active goal, or ``None``.

    ``width`` is the column budget after the elapsed indicator. The pause
    key and the ``/goal resume`` pointer survive as details are dropped.
    """
    snapshot = getattr(chat, "goal_snapshot", None)
    if snapshot is None:
        return None
    current = max(snapshot.current_round, snapshot.completed_rounds)
    rounds = f"{current}/{snapshot.budget.max_rounds}"
    stopping = bool(getattr(chat, "stopping", False))
    running = bool(getattr(chat, "turn_running", False))
    if snapshot.status in ("working", "verifying"):
        if stopping:
            return "pausing goal…", "status-busy"
        if not running:
            return None
        prefix = f"goal {rounds} · "
        if snapshot.verify_phase == "checks":
            progress = getattr(chat, "goal_check_progress", None)
            detail = (
                f"verifying (check {progress[0]}/{progress[1]})"
                if progress
                else "verifying (checks)"
            )
            phase = "verifying"
        elif snapshot.verify_phase == "reviewer":
            detail = "verifying (reviewer…)"
            phase = "verifying"
        else:
            activity = getattr(chat, "current_tool", None)
            phase = "working"
            if activity:
                detail = f"working (tool: {activity}…)"
            elif getattr(chat, "streaming_text", False):
                detail = "working (generating…)"
            else:
                detail = "working (thinking…)"
        return (
            _fit(
                (
                    f"{prefix}{detail} · ctrl+c pause",
                    f"{prefix}{phase} · ctrl+c pause",
                    f"{prefix}ctrl+c pause",
                ),
                width,
            ),
            "status-busy",
        )
    if snapshot.status == "paused":
        if running:
            return None  # a manual intervention turn owns the status row
        reason = snapshot.stop_reason or "paused"
        done = f"{snapshot.completed_rounds}/{snapshot.budget.max_rounds}"
        return (
            _fit(
                (
                    f"goal paused ({done}, {reason}) · /goal resume · /goal clear",
                    f"goal paused ({done}, {reason}) · /goal resume",
                    f"goal paused ({done}) · /goal resume",
                    f"goal paused {done} · /goal resume",
                    "goal paused · /goal resume",
                ),
                width,
            ),
            "status-paused",
        )
    if snapshot.status == "achieved":
        if running:
            return None
        return (
            f"goal achieved ({snapshot.completed_rounds}/{snapshot.budget.max_rounds})",
            "status-idle",
        )
    if snapshot.status == "failed":
        if running:
            return None
        return f"goal failed ({snapshot.stop_reason}) · /goal clear", "status-error"
    return None


def goal_steering_lines(chat: Any) -> list[str] | None:
    """The pending goal steering preview for ``#queue-view``."""
    snapshot = getattr(chat, "goal_snapshot", None)
    if snapshot is None or not snapshot.pending_steering:
        return None
    if snapshot.status not in ("working", "verifying"):
        return None
    lines = [
        f"steering [{index + 1}] {_one_line(text)}"
        for index, text in enumerate(snapshot.pending_steering[:3])
    ]
    hidden = len(snapshot.pending_steering) - 3
    if hidden > 0:
        lines.append(f"  … +{hidden} more")
    return lines


def goal_info_line(chat: Any) -> str | None:
    """The ``/help`` session-info line for an active goal."""
    snapshot = getattr(chat, "goal_snapshot", None)
    if snapshot is None:
        return None
    current = max(snapshot.current_round, snapshot.completed_rounds)
    return f"{snapshot.status.capitalize()} · Round {current}/{snapshot.budget.max_rounds}"


def format_goal_status(snapshot: GoalSnapshot | None) -> list[Text]:
    """Align the goal state, verification criteria and budget details."""
    if snapshot is None:
        return [muted("No active goal.")]
    criteria = snapshot.criteria
    budget = snapshot.budget
    current = max(snapshot.current_round, snapshot.completed_rounds)
    total_checks = len(criteria.checks)
    checks = f"{total_checks} {'check' if total_checks == 1 else 'checks'}"
    elapsed = f"{snapshot.active_elapsed_seconds:.0f}s/{budget.max_duration_seconds:.0f}s"
    items = [
        ("Goal ID", snapshot.goal_id),
        ("State", snapshot.status.capitalize()),
        ("Objective", _one_line(snapshot.objective, 76)),
        ("Rounds", f"{current}/{budget.max_rounds}"),
        ("Stalls", f"{snapshot.consecutive_stalls}/{budget.max_stalls}"),
        ("Active time", elapsed),
        ("Pending steering", str(len(snapshot.pending_steering))),
        ("Criteria", f"{checks} · Reviewer "
                     f"{'on' if criteria.reviewer else 'off'}"),
    ]
    if snapshot.stop_reason:
        items.append(("Stop reason", snapshot.stop_reason))
    items.extend(
        (f"Check {index}", _one_line(command, 96))
        for index, command in enumerate(criteria.checks, 1)
    )
    if snapshot.rounds:
        record = snapshot.rounds[-1]
        row = f"Round {record.round_no} · {record.passed_checks}/{len(record.checks)} checks passed"
        if record.review is not None:
            row += f"{SEPARATOR}Review {record.review.verdict} · {record.review.summary}"
        items.append(("Last round", row))
    if snapshot.status == "paused":
        items.append(("Resume", "/goal resume [--max-rounds N] [--max-duration DUR] [NOTE]"))
    return detail_rows(items)


# ---- command dispatch --------------------------------------------------------------


def run_goal_command(app: Any, argument: str) -> None:
    """Dispatch one ``/goal ...`` invocation against the chat session."""
    writer = app._writer
    chat = app._chat
    command = parse_goal_command(argument)
    if command.error:
        writer.post_line(f"/goal: {command.error}", "error")
        return
    try:
        if command.action == "usage":
            if chat.goal_snapshot is not None:
                writer.post_result("Goal status", format_goal_status(chat.goal_snapshot))
            else:
                writer.post_line(
                    f"usage: {_GOAL_USAGE}\n"
                    "  /goal status · /goal pause · /goal resume [NOTE] · /goal clear",
                    "note",
                )
        elif command.action == "status":
            writer.post_result("Goal status", format_goal_status(chat.goal_snapshot))
        elif command.action == "pause":
            chat.pause_goal()
            writer.post_line("Goal pause requested · Finishing the current step", "note")
        elif command.action == "resume":
            chat.resume_goal(
                max_rounds=command.max_rounds,
                max_stalls=command.max_stalls,
                max_duration_seconds=command.max_duration_seconds,
                steering=(command.steering,) if command.steering else (),
            )
        elif command.action == "clear":
            chat.clear_goal()
            writer.divider("goal cleared")
        elif command.action == "start":
            criteria = GoalCriteria(checks=command.checks, reviewer=not command.no_review)
            budget = GoalBudget(
                max_rounds=(
                    command.max_rounds if command.max_rounds is not None else DEFAULT_MAX_ROUNDS
                ),
                max_stalls=(
                    command.max_stalls if command.max_stalls is not None else DEFAULT_MAX_STALLS
                ),
                max_duration_seconds=(
                    command.max_duration_seconds
                    if command.max_duration_seconds is not None
                    else DEFAULT_MAX_DURATION_SECONDS
                ),
                check_timeout_seconds=(
                    command.check_timeout_seconds
                    if command.check_timeout_seconds is not None
                    else DEFAULT_CHECK_TIMEOUT_SECONDS
                ),
            )
            chat.start_goal(command.objective, criteria, budget)
    except SnowError as err:
        steps = " ".join(err.next_steps or ())
        text = f"/goal: error[{err.code}]: {err.message}"
        writer.post_line(f"{text}\n  next: {steps}" if steps else text, "error")
