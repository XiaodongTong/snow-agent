"""CLI handlers for the ``daemon`` command family: start, stop and status."""

from __future__ import annotations

from collections.abc import Callable

from ..core import services
from .parser import ParsedInvocation
from .render import emit_json, success_envelope


def _print_occupied(result: dict) -> None:
    """This config directory's workspaces held by another config directory."""
    occupied = result.get("occupied") or []
    if not occupied:
        return
    print("workspaces held by another snow-agent config directory:")
    for item in occupied:
        holder = item.get("holder") or {}
        print(f"  {item.get('workspace')}")
        print(
            f"    held by {holder.get('config_dir')}"
            f" (daemon pid {holder.get('daemon_pid')}, task {holder.get('task_id')})"
        )
        print(
            "    tasks for this workspace queue here until that task finishes;"
            " they are not lost."
        )


def _cmd_daemon_start(parsed: ParsedInvocation) -> int:
    result = services.daemon_start()
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    if result.get("already_running"):
        print(f"Daemon already running (pid {result.get('pid')}).")
    else:
        print(f"Daemon started (pid {result.get('pid')}).")
    _print_occupied(result)
    return 0


def _cmd_daemon_stop(parsed: ParsedInvocation) -> int:
    result = services.daemon_stop()
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    if result.get("was_running"):
        print("Daemon stop requested; active workers finish their rounds.")
    else:
        print("Daemon was not running.")
    return 0


def _cmd_daemon_status(parsed: ParsedInvocation) -> int:
    result = services.daemon_status()
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    if result.get("running"):
        print(f"Daemon running (pid {result['pid']}).")
    else:
        print("Daemon not running.")
        print("  next: snow-agent daemon start")
    counts = result.get("tasks") or {}
    print(
        "tasks: "
        + "  ".join(f"{state}={counts.get(state, 0)}" for state in counts)
    )
    jobs = result.get("jobs") or {}
    if jobs:
        print(
            f"jobs: total={jobs.get('total', 0)} enabled={jobs.get('enabled', 0)}"
            f" running={jobs.get('running', 0)}"
        )
    for active in result.get("active") or []:
        print(f"  active: {active['task_id']} stage={active['stage']}"
              f" worker_pid={active.get('worker_pid')}")
    _print_occupied(result)
    return 0


HANDLERS: dict[tuple[str, ...], Callable[[ParsedInvocation], int]] = {
    ("daemon", "start"): _cmd_daemon_start,
    ("daemon", "stop"): _cmd_daemon_stop,
    ("daemon", "status"): _cmd_daemon_status,
}
