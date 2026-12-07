"""Registered-command services: the reusable local CLI entries in ``config.json``."""

from __future__ import annotations

from typing import Any

from ..config import CommandConfig, ConfigStore
from ..errors import SnowError
from ..execution import execute
from ..models import ExecutionRequest, ExecutionResult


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
