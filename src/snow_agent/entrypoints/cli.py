"""CLI entry point.

Dispatch rule: no arguments in an interactive terminal (stdin and stdout are
both ttys) opens the interactive TUI agent with the user-level model
configuration and the current directory as the workspace (see
:mod:`snow_agent.entrypoints.tui`); otherwise the root help is shown. Any
argument selects a CLI command.
"""

from __future__ import annotations

import sys

from ..cli.app import run_cli
from . import tui


def _interactive_terminal() -> bool:
    try:
        stdin_tty = bool(sys.stdin is not None and sys.stdin.isatty())
        stdout_tty = bool(sys.stdout is not None and sys.stdout.isatty())
    except (OSError, ValueError, AttributeError):
        return False
    return stdin_tty and stdout_tty


def main(argv: list[str] | None = None) -> int:
    """Console entry point. Returns the process exit code."""
    args = list(sys.argv[1:]) if argv is None else list(argv)
    if not args:
        if _interactive_terminal():
            return tui.launch(args)
        return run_cli([])
    return run_cli(args)
