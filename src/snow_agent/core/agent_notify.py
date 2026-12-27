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

_TITLE = "snow-agent"
_TTY = "/dev/tty"
_SUPPORTED = sys.platform == "darwin"
#: ``TERM_PROGRAM`` of terminals that turn a notification sequence into their
#: own notification. iTerm2 takes a rich one, the others the OSC 9 message.
_RICH_TERMINAL = "iTerm.app"
_OSC9_TERMINALS = frozenset({"ghostty", "WezTerm", "kitty"})
#: A multiplexer consumes sequences meant for the terminal behind it.
_MULTIPLEXER_VARS = ("TMUX", "STY")
_BODY_LIMIT = 200
_SUBTITLE_LIMIT = 60
#: ``SNOW_AGENT_NOTIFY=0`` keeps automation and the test suite silent.
_DISABLE_ENV = "SNOW_AGENT_NOTIFY"
_OFF_VALUES = frozenset({"0", "off", "false", "no"})
#: Stops the person asked for: they are at the terminal that sent them.
_USER_STOP_CODES = frozenset({"turn_cancelled", "goal_cancelled"})
_GOAL_MESSAGES = {"achieved": "Goal achieved", "failed": "Goal failed", "paused": "Goal paused"}
#: Joins a state label to the content that explains it.
_JOINER = " · "
_ELLIPSIS = "…"
_FENCE = "```"
_HEADING = re.compile(r"#{1,6}\s+")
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
            return event.outcome != "cancelled"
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


def _excerpt(text: str, limit: int) -> str:
    """Abbreviate a reply to at most ``limit`` characters for someone reading a banner.

    Fenced code blocks, heading markers and emphasis are dropped; what remains
    is flattened to one line and, once it does not fit, cut with an ellipsis.
    """
    lines: list[str] = []
    fenced = False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith(_FENCE):
            fenced = not fenced
            continue
        if not fenced:
            lines.append(_HEADING.sub("", line))
    flat = _clean(" ".join(lines))
    for mark in _MARKUP:
        flat = flat.replace(mark, "")
    if len(flat) <= limit:
        return flat
    return flat[: max(limit, 1) - 1].rstrip() + _ELLIPSIS


def _labelled(label: str, content: str) -> str:
    """``label · content`` with the content abbreviated to the room the label leaves."""
    room = _BODY_LIMIT - len(label) - len(_JOINER)
    content = _excerpt(content, room) if room > 0 else ""
    return f"{label}{_JOINER}{content}" if content else label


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


def _native_sequence(body: str, subtitle: str) -> str | None:
    program = os.environ.get("TERM_PROGRAM", "")
    if program == _RICH_TERMINAL:
        parts = [f"title={_encode(_TITLE)}"]
        if subtitle:
            parts.append(f"subtitle={_encode(subtitle)}")
        parts.append(f"message={_encode(body)}")
        return "\x1b]1337;Notification=" + ";".join(parts) + "\x1b\\"
    if program in _OSC9_TERMINALS:
        prefix = f"{_TITLE} [{subtitle}]" if subtitle else _TITLE
        return f"\x1b]9;{prefix}: {body}\x1b\\"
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


def post_notification(body: str, *, subtitle: str = "") -> bool:
    """Hand one notification to the terminal and tell whether it was written.

    Only a terminal with its own notification sequence gets one. Unsupported
    platforms, every other terminal and ``SNOW_AGENT_NOTIFY=0`` return
    ``False`` without writing anything.
    """
    if not can_notify():
        return False
    body, subtitle = _clean(body)[:_BODY_LIMIT], _clean(subtitle)[:_SUBTITLE_LIMIT]
    if not body:
        return False
    if subtitle == _TITLE:
        subtitle = ""
    sequence = _native_sequence(body, subtitle)
    return sequence is not None and _write_tty(sequence)


def _workspace_label(workspace: str | None) -> str:
    path = os.path.normpath(workspace or os.getcwd())
    return os.path.basename(path) or path


def _stdout_is_terminal() -> bool:
    try:
        return bool(sys.stdout is not None and sys.stdout.isatty())
    except (OSError, ValueError, AttributeError):
        return False


def notify_run_finished(
    error: SnowError | None,
    *,
    workspace: str | None = None,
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
        body = _labelled(label, objective) if objective else (_excerpt(reply, _BODY_LIMIT) or label)
    elif error.code in _USER_STOP_CODES:
        return False
    else:
        body = f"{subject} failed [{error.code}]"
    return post_notification(body, subtitle=_workspace_label(workspace))


def notify_chat_turn(
    outcome: str,
    *,
    error: SnowError | None = None,
    workspace: str | None = None,
    reply: str = "",
) -> bool:
    """Announce a finished reply by an abbreviation of it, or a failed turn.

    A cancelled turn stays silent.
    """
    if outcome == "finished":
        body = _excerpt(reply, _BODY_LIMIT) or "Reply finished"
    elif outcome == "failed":
        body = f"Turn failed [{error.code}]" if error is not None else "Turn failed"
    else:
        return False
    return post_notification(body, subtitle=_workspace_label(workspace))


def notify_chat_goal(status: str, *, workspace: str | None = None, objective: str = "") -> bool:
    """Announce that a Goal reached a state where nothing continues on its own."""
    body = _GOAL_MESSAGES.get(status)
    if body is None:
        return False
    return post_notification(_labelled(body, objective), subtitle=_workspace_label(workspace))


__all__ = [
    "ChatNotifications",
    "can_notify",
    "notify_chat_goal",
    "notify_chat_turn",
    "notify_run_finished",
    "post_notification",
]
