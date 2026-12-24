"""Desktop notifications for agent work that ended while nobody had to watch.

On macOS a terminal that posts notifications itself gets the escape sequence
for one, so clicking it returns to the terminal that sent it. Every other
terminal posts through ``osascript``, which the system attributes to Script
Editor; other platforms stay silent. Posting is best-effort: a notification
that cannot be delivered never affects the run that asked for it.
"""

from __future__ import annotations

import base64
import os
import subprocess
import sys
import threading

from .errors import SnowError

_TITLE = "snow-agent"
_OSASCRIPT = "/usr/bin/osascript"
_TTY = "/dev/tty"
_SUPPORTED = sys.platform == "darwin"
#: ``TERM_PROGRAM`` of terminals that turn a notification sequence into their
#: own notification. iTerm2 takes a rich one, the others the OSC 9 message.
_RICH_TERMINAL = "iTerm.app"
_OSC9_TERMINALS = frozenset({"ghostty", "WezTerm", "kitty"})
#: A multiplexer consumes sequences meant for the terminal behind it.
_MULTIPLEXER_VARS = ("TMUX", "STY")
_TIMEOUT_SECONDS = 5.0
_BODY_LIMIT = 200
_SUBTITLE_LIMIT = 60
#: ``SNOW_AGENT_NOTIFY=0`` keeps automation and the test suite silent.
_DISABLE_ENV = "SNOW_AGENT_NOTIFY"
_OFF_VALUES = frozenset({"0", "off", "false", "no"})
#: Stops the person asked for: they are at the terminal that sent them.
_USER_STOP_CODES = frozenset({"turn_cancelled", "goal_cancelled"})
_GOAL_MESSAGES = {"achieved": "Goal achieved", "failed": "Goal failed", "paused": "Goal paused"}


def _clean(text: str, limit: int) -> str:
    """Collapse whitespace and drop control characters so the text is safe to quote."""
    kept = "".join(ch for ch in text if ch.isprintable() or ch.isspace())
    return " ".join(kept.split())[:limit]


def _quote(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


def _encode(text: str) -> str:
    return base64.b64encode(text.encode()).decode("ascii")


def _native_sequence(body: str, subtitle: str) -> str | None:
    """Sequence the hosting terminal turns into a notification of its own.

    ``None`` when the terminal is unknown, behind tmux or screen, or simply
    has no notification sequence; those get ``osascript`` instead.
    """
    if any(os.environ.get(name) for name in _MULTIPLEXER_VARS):
        return None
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


def _post(body: str, subtitle: str) -> bool:
    script = f'display notification "{_quote(body)}" with title "{_TITLE}"'
    if subtitle:
        script += f' subtitle "{_quote(subtitle)}"'
    try:
        done = subprocess.run(
            [_OSASCRIPT, "-e", script],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def post_notification(body: str, *, subtitle: str = "", background: bool = False) -> bool:
    """Post one system notification and tell whether it was handed over.

    A terminal with its own notification sequence gets it first. Otherwise
    ``osascript`` posts; ``background`` hands that to a daemon thread for
    callers running on an event loop. Unsupported platforms and
    ``SNOW_AGENT_NOTIFY=0`` return ``False`` without starting anything.
    """
    off = os.environ.get(_DISABLE_ENV, "").strip().lower() in _OFF_VALUES
    if not _SUPPORTED or off:
        return False
    body, subtitle = _clean(body, _BODY_LIMIT), _clean(subtitle, _SUBTITLE_LIMIT)
    if not body:
        return False
    sequence = _native_sequence(body, subtitle)
    if sequence is not None and _write_tty(sequence):
        return True
    if not background:
        return _post(body, subtitle)
    threading.Thread(target=_post, args=(body, subtitle), daemon=True).start()
    return True


def _workspace_label(workspace: str | None) -> str:
    path = os.path.normpath(workspace or os.getcwd())
    return os.path.basename(path) or path


def _stdout_is_terminal() -> bool:
    try:
        return bool(sys.stdout is not None and sys.stdout.isatty())
    except (OSError, ValueError, AttributeError):
        return False


def notify_run_finished(
    error: SnowError | None, *, workspace: str | None = None, subject: str = "Task"
) -> bool:
    """Announce the end of ``agent run`` to the person who launched it.

    ``error`` is ``None`` when the run succeeded. Pipes and the delegation
    worker launch runs without a terminal to notify, so those stay silent;
    so do the stops the person asked for.
    """
    if not _stdout_is_terminal():
        return False
    if error is None:
        body = f"{subject} finished"
    elif error.code in _USER_STOP_CODES:
        return False
    else:
        body = f"{subject} failed [{error.code}]"
    return post_notification(body, subtitle=_workspace_label(workspace))


def notify_chat_turn(
    outcome: str, *, error: SnowError | None = None, workspace: str | None = None
) -> bool:
    """Announce a finished reply or a failed turn; a cancelled turn stays silent."""
    if outcome == "finished":
        body = "Reply finished"
    elif outcome == "failed":
        body = f"Turn failed [{error.code}]" if error is not None else "Turn failed"
    else:
        return False
    return post_notification(body, subtitle=_workspace_label(workspace), background=True)


def notify_chat_goal(status: str, *, workspace: str | None = None) -> bool:
    """Announce that a Goal reached a state where nothing continues on its own."""
    body = _GOAL_MESSAGES.get(status)
    if body is None:
        return False
    return post_notification(body, subtitle=_workspace_label(workspace), background=True)


__all__ = [
    "notify_chat_goal",
    "notify_chat_turn",
    "notify_run_finished",
    "post_notification",
]
