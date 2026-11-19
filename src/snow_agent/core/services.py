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
from .skills import install_snow_skill
from .task_ipc import client_report
from .task_transport import remote_call

__all__ = [
    "add_command",
    "add_host",
    "check_command",
    "cancel_delegation",
    "daemon_start",
    "daemon_status",
    "daemon_stop",
    "delegate_models",
    "delegate_targets",
    "execute",
    "init_config",
    "install_snow_skill",
    "list_commands",
    "list_delegations",
    "list_hosts",
    "read_plan_input",
    "remove_command",
    "remove_host",
    "report_stage",
    "resume_delegation",
    "run_command",
    "show_command",
    "show_delegation",
    "show_host",
    "submit_delegation",
    "test_host",
    "upgrade_package",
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


# ---- delegation -------------------------------------------------------------


def read_plan_input(*, file: str | None, task: str | None) -> str:
    """Read the plan text exactly once (--file xor --task)."""
    if (file is None) == (task is None):
        raise SnowError(
            "invalid_arguments",
            "Provide exactly one of --file or --task.",
            next_steps=(
                "Use --file PLAN.md for a plan file or --task 'TEXT' for inline"
                " text.",
            ),
        )
    if task is not None:
        return task
    try:
        raw = open(file, "rb").read()  # noqa: SIM115 - read-once, closed by gc scope
    except OSError as err:
        raise SnowError(
            "invalid_task_input",
            f"The plan file {file!r} could not be read: {err}",
            next_steps=("Check the path and permissions on the calling machine.",),
        ) from err
    from .task_contract import load_input_text

    return load_input_text(raw)


def submit_delegation(
    *,
    cwd: str,
    agent: str,
    file: str | None = None,
    task: str | None = None,
    host: str = "local",
    workflow: str | None = None,
    idempotency_key: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    reasoning: str | None = None,
    fast: bool = False,
) -> dict[str, Any]:
    task_text = read_plan_input(file=file, task=task)
    result = remote_call(
        host,
        "submit",
        {
            "cwd": cwd,
            "agent": agent,
            "task_text": task_text,
            "workflow": workflow,
            "idempotency_key": idempotency_key,
            "provider": provider,
            "model": model,
            "reasoning": reasoning,
            "fast": fast,
        },
    )
    if (provider or model or reasoning or fast) and "model_selection_request" not in result:
        # An executor predating task-level selection ignores the selection
        # params and answers with a task view that lacks the field; the task
        # would run on the agent's own model against the caller's intent.
        raise SnowError(
            "executor_model_selection_unsupported",
            f"Task {result.get('task_id')} was created but the executor's"
            " snow-agent ignored the model selection (its installed version"
            " predates task-level selection).",
            next_steps=(
                f"Cancel it with 'snow-agent task cancel {result.get('task_id')}'.",
                "Upgrade snow-agent on the execution device ('snow-agent upgrade')"
                " and restart its daemon, then resubmit.",
            ),
            details={"task_id": result.get("task_id")},
        )
    return result


def list_delegations(*, host: str = "local", cwd: str | None = None) -> list[dict[str, Any]]:
    result = remote_call(host, "list", {"cwd": cwd})
    return result["tasks"]


def show_delegation(task_id: str, *, host: str = "local") -> dict[str, Any]:
    return remote_call(host, "show", {"task_id": task_id})


def cancel_delegation(task_id: str, *, host: str = "local") -> dict[str, Any]:
    return remote_call(host, "cancel", {"task_id": task_id})


def resume_delegation(task_id: str, *, host: str = "local") -> dict[str, Any]:
    return remote_call(host, "resume", {"task_id": task_id})


def delegate_targets(*, host: str = "local") -> list[dict[str, Any]]:
    result = remote_call(host, "targets", {})
    return result["targets"]


def delegate_models(agent: str, *, host: str = "local") -> dict[str, Any]:
    """The execution device's provider/model/reasoning catalog for one agent."""
    result = remote_call(host, "models", {"agent": agent})
    return result["catalog"]


def report_stage(task_id: str, stage: str, evidence_file: str) -> dict[str, Any]:
    return client_report(task_id, stage, evidence_file)


# ---- daemon -----------------------------------------------------------------


def _daemon_control():
    from ..runtime.daemon import DaemonControl

    return DaemonControl()


def daemon_start() -> dict[str, Any]:
    return _daemon_control().start()


def daemon_stop() -> dict[str, Any]:
    return _daemon_control().stop()


def daemon_status() -> dict[str, Any]:
    return _daemon_control().status()


def _daemon_is_running() -> bool:
    try:
        return bool(_daemon_control().is_running())
    except OSError:
        return False


def upgrade_package(*, check_only: bool = False) -> dict[str, Any]:
    """Upgrade this install, and note when a running daemon still has old code."""
    from .upgrade import upgrade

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
