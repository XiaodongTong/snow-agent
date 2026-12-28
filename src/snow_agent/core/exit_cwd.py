"""Keep the shell in the workspace the interactive chat ended in.

A child process cannot change its parent shell's working directory, but it
can simulate keystrokes: ``TIOCSTI`` queues input as if the user had typed
it, so once the chat exits the shell reads ``cd '<workspace>'`` and runs
it. No shell setup is involved. Where the terminal refuses injected input,
the command is printed for the user to run instead.
"""

from __future__ import annotations

import shlex
import sys
from pathlib import Path


def exit_cwd_command(final: Path) -> str:
    """The command line that moves a shell to ``final``."""
    if sys.platform == "win32":
        return "Set-Location -LiteralPath '" + str(final).replace("'", "''") + "'\n"
    return f"cd {shlex.quote(str(final))}\n"


def follow_exit_cwd(started: Path, final: Path) -> bool:
    """Type ``cd <final>`` into the terminal once a chat left ``started``.

    Returns True when the command was queued as terminal input. Call it as
    the last step before the process exits: nothing may read the terminal
    after it, because the keystrokes are meant for the shell that is waiting
    for this process to return.
    """
    if final == started:
        return False
    command = exit_cwd_command(final)
    if sys.platform == "win32":
        sys.stdout.write(f"To stay in the chat's workspace, run: {command}")
        return False
    try:
        import fcntl
        import termios

        fd = sys.stdin.fileno()
        attrs = termios.tcgetattr(fd)
        # The shell shows the command at its prompt; the terminal must not
        # echo it a second time right below the chat.
        quiet = list(attrs)
        quiet[3] &= ~termios.ECHO
        termios.tcsetattr(fd, termios.TCSANOW, quiet)
        try:
            for byte in command.encode("utf-8"):
                fcntl.ioctl(fd, termios.TIOCSTI, bytes([byte]))
        finally:
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
    except (AttributeError, ImportError, OSError, ValueError):
        sys.stdout.write(f"To stay in the chat's workspace, run: {command}")
        return False
    return True
