"""Browser automation capability services."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from ..browser_runtime import setup_browser_runtime
from ..browser_sessions import (
    DEFAULT_SESSION_NAME,
    clean_browser_sessions,
    connect_browser,
    get_browser_status,
    run_browser_command,
)


def browser_setup(
    *,
    install_node: bool = True,
    install_browser: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Bootstrap managed Node LTS (if needed), ``@playwright/cli`` and default config."""
    return setup_browser_runtime(
        install_node=install_node,
        install_browser=install_browser,
        force=force,
    )


def browser_status(*, probe_timeout_s: float = 5.0) -> dict[str, Any]:
    """Inspect Node, ``playwright-cli``, system browsers, live targets and sessions."""
    return get_browser_status(probe_timeout_s=probe_timeout_s)


def browser_connect(
    *,
    mode: str = "auto",
    wait_s: float = 60.0,
    session: str = DEFAULT_SESSION_NAME,
    on_waiting: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Guide and wait to attach to the user's real Chrome/Edge instance."""
    return connect_browser(
        mode=mode,
        wait_s=wait_s,
        session=session,
        on_waiting=on_waiting,
    )


def browser_run(
    args: Sequence[str],
    *,
    session: str = DEFAULT_SESSION_NAME,
    attach: str = "auto",
    isolated: bool = False,
    timeout_s: float = 120.0,
) -> dict[str, Any]:
    """Run one ``playwright-cli`` command in an isolated session directory."""
    return run_browser_command(
        args,
        session=session,
        attach=attach,
        isolated=isolated,
        timeout_s=timeout_s,
    )


def browser_clean(
    *,
    session: str | None = None,
    clean_all: bool = False,
) -> dict[str, Any]:
    """Remove temporary session artifact directories without closing real Chrome."""
    return clean_browser_sessions(session=session, clean_all=clean_all)
