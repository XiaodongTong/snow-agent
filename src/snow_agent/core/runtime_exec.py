"""Build subprocess invocations for Snow's own CLI and internal runtime modules."""

from __future__ import annotations

import sys

INTERNAL_MODULE_FLAG = "--_snow-internal-module"


def is_frozen() -> bool:
    """Return True when running from a frozen standalone executable."""
    return bool(getattr(sys, "frozen", False))


def module_command(module: str, *args: str) -> list[str]:
    """Return argv to launch a Snow module in a child process.

    Standard Python installations run ``sys.executable -m <module> ...``.
    Frozen standalone executables re-enter the binary itself: ``snow_agent``
    runs the normal CLI while internal runtime modules dispatch via
    :data:`INTERNAL_MODULE_FLAG`.
    """
    if is_frozen():
        if module == "snow_agent":
            return [sys.executable, *args]
        return [sys.executable, INTERNAL_MODULE_FLAG, module, *args]
    return [sys.executable, "-m", module, *args]
