"""High-level capability operations shared by every frontend.

The CLI and any future TUI/agent loop call these functions; the behaviour
lives here while frontends only parse input and render results.
"""

from __future__ import annotations

from typing import Any

from .config import CommandConfig, ConfigStore
from .errors import SnowError
from .execution import execute
from .models import ExecutionRequest, ExecutionResult
from .probes import check_command, test_host

__all__ = [
    "add_command",
    "add_host",
    "check_command",
    "execute",
    "init_config",
    "list_commands",
    "list_hosts",
    "remove_command",
    "remove_host",
    "run_command",
    "show_command",
    "show_host",
    "test_host",
]


def init_config(store: ConfigStore | None = None) -> dict[str, Any]:
    return (store or ConfigStore()).init()


def add_host(name: str, ssh_destination: str, store: ConfigStore | None = None) -> dict[str, Any]:
    return (store or ConfigStore()).add_host(name, ssh_destination)


def list_hosts(store: ConfigStore | None = None) -> list[dict[str, Any]]:
    return (store or ConfigStore()).list_hosts()


def show_host(name: str, store: ConfigStore | None = None) -> dict[str, Any]:
    return (store or ConfigStore()).show_host(name)


def remove_host(name: str, store: ConfigStore | None = None) -> dict[str, Any]:
    return (store or ConfigStore()).remove_host(name)


def add_command(
    name: str,
    host: str,
    bin_path: str,
    cwd: str | None,
    store: ConfigStore | None = None,
) -> dict[str, Any]:
    return (store or ConfigStore()).add_command(name, host, bin_path, cwd)


def list_commands(store: ConfigStore | None = None) -> list[dict[str, Any]]:
    return (store or ConfigStore()).list_commands()


def show_command(name: str, store: ConfigStore | None = None) -> dict[str, Any]:
    return (store or ConfigStore()).show_command(name)


def remove_command(name: str, store: ConfigStore | None = None) -> dict[str, Any]:
    return (store or ConfigStore()).remove_command(name)


def resolve_command(name: str, store: ConfigStore | None = None) -> CommandConfig:
    """Return the registered command configuration or raise command_not_found."""
    effective_store = store or ConfigStore()
    cmd = next((item for item in effective_store.load().commands if item.name == name), None)
    if cmd is None:
        raise SnowError(
            "command_not_found",
            f"Command {name!r} is not registered.",
            next_steps=(
                "Run 'snow-agent command list' to see registered commands.",
                "Register it with 'snow-agent command add <alias> --host <host>"
                " --bin <executable>'.",
            ),
        )
    return cmd


def run_command(
    name: str,
    argv: tuple[str, ...],
    *,
    timeout: float | None = None,
    capture: bool = True,
    store: ConfigStore | None = None,
) -> ExecutionResult:
    """Run a registered command's executable with ``argv`` as its arguments."""
    cmd = resolve_command(name, store)
    request = ExecutionRequest(
        host=cmd.host, argv=(cmd.bin, *argv), cwd=cmd.cwd, timeout=timeout
    )
    return execute(request, capture=capture, store=store)
