"""Interactive TUI agent entry point (reserved).

Future behaviour: invoking ``snow-agent`` with no arguments launches the
built-in interactive TUI agent loop, similar to opencode or claude code. The
TUI must drive ``snow_agent.core`` directly (the capability declarations and
the execution core); neither ``core`` nor ``cli`` depends on this module, so
the TUI can be added without touching them.

Until the TUI exists, a no-argument invocation degrades to the root help.
"""

from __future__ import annotations


def launch(argv: list[str]) -> int:
    """Launch the interactive TUI. Currently degrades to the root help."""
    from ..cli.app import run_cli

    return run_cli([])
