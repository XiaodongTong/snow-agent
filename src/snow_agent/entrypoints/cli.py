"""CLI entry point.

Dispatch rule: no arguments means the caller wants the interactive TUI agent
(see :mod:`snow_agent.entrypoints.tui`); any argument selects a CLI command.
"""

from __future__ import annotations

import sys

from ..cli.app import run_cli
from . import tui


def main(argv: list[str] | None = None) -> int:
    """Console entry point. Returns the process exit code."""
    args = list(sys.argv[1:]) if argv is None else list(argv)
    if not args:
        return tui.launch(args)
    return run_cli(args)
