"""Daemon services: start, stop and status of the local Task Daemon, and the
package upgrade that reports a daemon still running the old code."""

from __future__ import annotations

from typing import Any


def _daemon_control():
    from ...runtime.daemon import DaemonControl

    return DaemonControl()


def daemon_start(port: int | None = None) -> dict[str, Any]:
    return _daemon_control().start(port=port)


def daemon_stop() -> dict[str, Any]:
    return _daemon_control().stop()


def daemon_status() -> dict[str, Any]:
    return _daemon_control().status()


def _daemon_is_running() -> bool:
    from ..daemon_state import running_pid
    from ..task_store import TaskStore

    try:
        return running_pid(TaskStore().base_dir) is not None
    except OSError:
        return False


def upgrade_package(*, check_only: bool = False) -> dict[str, Any]:
    """Upgrade this install, and note when a running daemon still has old code."""
    from ..upgrade import upgrade

    result = upgrade(check_only=check_only)
    running = _daemon_is_running()
    result["daemon_running"] = running
    if running and result.get("updated"):
        steps = list(result.get("next_steps") or [])
        for step in ("snow-agent daemon stop", "snow-agent daemon start"):
            if step not in steps:
                steps.append(step)
        result["next_steps"] = steps
    return result
