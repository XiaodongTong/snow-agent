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
from ..core.runtime_exec import INTERNAL_MODULE_FLAG
from . import tui


def _interactive_terminal() -> bool:
    try:
        stdin_tty = bool(sys.stdin is not None and sys.stdin.isatty())
        stdout_tty = bool(sys.stdout is not None and sys.stdout.isatty())
    except (OSError, ValueError, AttributeError):
        return False
    return stdin_tty and stdout_tty


def _run_internal_module(module: str, args: list[str]) -> int:
    if module == "snow_agent.runtime.daemon":
        from ..runtime import daemon

        return daemon.main([sys.argv[0], *args])
    if module == "snow_agent.runtime.worker":
        from ..runtime import worker

        return worker.main([sys.argv[0], *args])
    if module == "snow_agent.runtime.session_host":
        from ..runtime import session_host

        return session_host.main()
    if module == "snow_agent.core.agent_search_worker":
        from ..core import agent_search_worker

        return agent_search_worker.main()
    if module == "snow_agent.runtime.job_runner":
        from ..runtime import job_runner

        return job_runner.main([sys.argv[0], *args])
    if module == "snow_agent.adapters._cursor_launch":
        from ..adapters import _cursor_launch

        return _cursor_launch.main(args)
    print(f"error: unknown internal module {module!r}", file=sys.stderr)
    return 2


def _configure_windows_stdio() -> None:
    if sys.platform != "win32":
        return
    import atexit
    import ctypes

    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass
    kernel = ctypes.windll.kernel32
    for get, set_cp in ((kernel.GetConsoleCP, kernel.SetConsoleCP),
                        (kernel.GetConsoleOutputCP, kernel.SetConsoleOutputCP)):
        original = get()
        if original and original != 65001 and set_cp(65001):
            atexit.register(set_cp, original)


def main(argv: list[str] | None = None) -> int:
    """Console entry point. Returns the process exit code."""
    _configure_windows_stdio()
    args = list(sys.argv[1:]) if argv is None else list(argv)
    if len(args) >= 2 and args[0] == INTERNAL_MODULE_FLAG:
        return _run_internal_module(args[1], args[2:])
    if not args:
        if _interactive_terminal():
            return tui.launch(args)
        return run_cli([])
    return run_cli(args)
