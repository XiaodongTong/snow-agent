"""Desktop notifications for agent work that ended while nobody had to watch.

On macOS a terminal that posts notifications itself gets the escape sequence
for one, so clicking it returns to the terminal that sent it. Every other
terminal, and every other platform, stays silent. Posting is best-effort: a
notification that cannot be delivered never affects the run that asked for it.

A finished reply is announced by an abbreviation of itself, so the banner says
what was answered; a Goal names the objective it stopped on.
"""

from __future__ import annotations

import base64
import os
import re
import sys

from . import agent_runtime as rt
from .agent_goal import GoalStateChanged
from .errors import SnowError

_TTY = "/dev/tty"
_SUPPORTED = sys.platform == "darwin"
#: ``TERM_PROGRAM`` of terminals that turn a notification sequence into their
#: own notification. iTerm2 takes a rich one, the others the OSC 9 message.
_RICH_TERMINAL = "iTerm.app"
_OSC9_TERMINALS = frozenset({"ghostty", "WezTerm", "kitty"})
#: A multiplexer consumes sequences meant for the terminal behind it.
_MULTIPLEXER_VARS = ("TMUX", "STY")
_BODY_LIMIT = 200
_TITLE_LIMIT = 40
#: ``SNOW_AGENT_NOTIFY=0`` keeps automation and the test suite silent.
_DISABLE_ENV = "SNOW_AGENT_NOTIFY"
_OFF_VALUES = frozenset({"0", "off", "false", "no"})
#: Stops the person asked for: they are at the terminal that sent them.
_USER_STOP_CODES = frozenset({"turn_cancelled", "goal_cancelled"})
_GOAL_MESSAGES = {"achieved": "Goal achieved", "failed": "Goal failed", "paused": "Goal paused"}
_JOINER = " · "
_ELLIPSIS = "…"
_FENCE = "```"
_HEADING = re.compile(r"^#{1,6}\s+")
_LINK = re.compile(r"!?\[([^\[\]\n]+)\]\((?:[^()\n]|\([^()\n]*\))*\)")
_LEAD_END = re.compile(r"\n|(?<=[。！？])\s*|(?<=[.!?])\s+")
#: Emphasis that only makes sense once the reply is rendered.
_MARKUP = ("**", "`")


class ChatNotifications:
    """Decide once per run at the runtime owner, independent of subscriptions."""

    def __init__(self) -> None:
        self._turn: int | None = None
        self._last_goal: int | None = None

    def observe(self, event: rt.RuntimeEvent, *, goal_running: bool) -> bool:
        # The host sees the start even if a terminal joins after commit or
        # after the replay buffer has dropped it. /compact has no TurnStarted.
        if isinstance(event, rt.SessionSwitched):
            self._turn = self._last_goal = None
        elif isinstance(event, rt.TurnStarted):
            if event.source != "goal" and not goal_running:
                self._turn = event.run_id
        elif isinstance(event, rt.TurnEnded) and event.run_id == self._turn:
            self._turn = None
            return event.outcome != "cancelled" and event.task_settled
        elif (
            isinstance(event, rt.GoalEventObserved)
            and isinstance(event.event, GoalStateChanged)
            and event.event.snapshot.status in _GOAL_MESSAGES
            and self._last_goal != event.run_id
        ):
            self._last_goal = event.run_id
            return True
        return False


def _clean(text: str) -> str:
    """Collapse whitespace and drop control characters so the text is safe to quote."""
    kept = "".join(ch for ch in text if ch.isprintable() or ch.isspace())
    return " ".join(kept.split())


def _plain_text(text: str) -> str:
    """Keep line boundaries until the reply lead has been selected."""
    lines: list[str] = []
    fenced = False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith(_FENCE):
            fenced = not fenced
            continue
        if fenced:
            continue
        line = _LINK.sub(r"\1", _HEADING.sub("", line))
        for mark in _MARKUP:
            line = line.replace(mark, "")
        if line := _clean(line):
            lines.append(line)
    return "\n".join(lines)


def _post_reply(reply: str, fallback: str) -> bool:
    """Use a short opening line or sentence once, only when there is more to say."""
    text = _plain_text(reply)
    boundary = _LEAD_END.search(text, 0, _TITLE_LIMIT + 1)
    if boundary and 4 <= boundary.start() <= _TITLE_LIMIT:
        body = text[boundary.end() :].lstrip()
        if body:
            return post_notification(body, title=text[: boundary.start()])
    return post_notification(text or fallback)


def _post_goal(label: str, objective: str) -> bool:
    content = _plain_text(objective)
    return post_notification(content, title=label) if content else post_notification(label)


def _encode(text: str) -> str:
    return base64.b64encode(text.encode()).decode("ascii")


def can_notify() -> bool:
    """Whether this terminal can participate in native notification delivery."""
    if not _SUPPORTED or os.environ.get(_DISABLE_ENV, "").strip().lower() in _OFF_VALUES:
        return False
    if any(os.environ.get(name) for name in _MULTIPLEXER_VARS):
        return False
    program = os.environ.get("TERM_PROGRAM", "")
    return program == _RICH_TERMINAL or program in _OSC9_TERMINALS


def _native_sequence(body: str, title: str) -> str | None:
    program = os.environ.get("TERM_PROGRAM", "")
    if program == _RICH_TERMINAL:
        parts = [f"title={_encode(title)}"] if title else []
        parts.append(f"message={_encode(body)}")
        return "\x1b]1337;Notification=" + ";".join(parts) + "\x1b\\"
    if program in _OSC9_TERMINALS:
        message = f"{title}{_JOINER}{body}" if title else body
        # A leading numeric command such as 4; selects another OSC 9 operation.
        if re.match(r"[0-9]+;", message):
            message = " " + message
        return f"\x1b]9;{message}\x1b\\"
    return None


def _write_tty(sequence: str) -> bool:
    """Write to the controlling terminal without touching the program's output."""
    try:
        fd = os.open(_TTY, os.O_WRONLY | getattr(os, "O_NOCTTY", 0))
    except OSError:
        return False
    try:
        data = sequence.encode()
        while data:
            data = data[os.write(fd, data) :]
    except OSError:
        return False
    finally:
        os.close(fd)
    return True


def post_notification(body: str, *, title: str = "") -> bool:
    """Hand one notification to the terminal and tell whether it was written.

    Only a terminal with its own notification sequence gets one. Unsupported
    platforms, every other terminal and ``SNOW_AGENT_NOTIFY=0`` return
    ``False`` without writing anything.
    """
    if not can_notify():
        return False
    body = _clean(body)
    if not body:
        return False
    if len(body) > _BODY_LIMIT:
        body = body[: _BODY_LIMIT - 1].rstrip() + _ELLIPSIS
    sequence = _native_sequence(body, _clean(title)[:_TITLE_LIMIT])
    return sequence is not None and _write_tty(sequence)


def _stdout_is_terminal() -> bool:
    try:
        return bool(sys.stdout is not None and sys.stdout.isatty())
    except (OSError, ValueError, AttributeError):
        return False


def notify_run_finished(
    error: SnowError | None,
    *,
    subject: str = "Task",
    reply: str = "",
    objective: str = "",
) -> bool:
    """Announce the end of ``agent run`` to the person who launched it.

    ``error`` is ``None`` when the run succeeded. A finished task shows its
    final ``reply`` abbreviated; a Goal instead names its ``objective`` after
    the state. Pipes and the delegation worker launch runs without a terminal
    to notify, so those stay silent; so do the stops the person asked for.
    """
    if not _stdout_is_terminal():
        return False
    if error is None:
        label = f"{subject} finished"
        if objective:
            return _post_goal(label, objective)
        return _post_reply(reply, label)
    if error.code in _USER_STOP_CODES:
        return False
    return post_notification(f"{subject} failed [{error.code}]")


def notify_chat_turn(
    outcome: str,
    *,
    error: SnowError | None = None,
    reply: str = "",
) -> bool:
    """Announce a finished reply by an abbreviation of it, or a failed turn.

    A cancelled turn stays silent.
    """
    if outcome == "finished":
        return _post_reply(reply, "Reply finished")
    if outcome == "failed":
        return post_notification(f"Turn failed [{error.code}]" if error else "Turn failed")
    return False


def notify_chat_goal(status: str, *, objective: str = "") -> bool:
    """Announce that a Goal reached a state where nothing continues on its own."""
    label = _GOAL_MESSAGES.get(status)
    return _post_goal(label, objective) if label else False


__all__ = [
    "ChatNotifications",
    "can_notify",
    "notify_chat_goal",
    "notify_chat_turn",
    "notify_run_finished",
    "post_notification",
]
