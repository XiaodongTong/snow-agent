"""Delegation services: the caller's task operations.

Task operations reach the execution device through ``remote_call``, which
serves ``local`` from this device's own daemon and a paired host over HTTP.
"""

from __future__ import annotations

from typing import Any

from ..errors import SnowError
from ..task_ipc import client_report
from ..task_transport import remote_call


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
    from ..task_contract import load_input_text

    return load_input_text(raw)


def submit_delegation(
    *,
    cwd: str,
    agent: str,
    file: str | None = None,
    task: str | None = None,
    title: str | None = None,
    host: str = "local",
    workflow: str | None = None,
    idempotency_key: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    reasoning: str | None = None,
    fast: bool = False,
    deliver_from: str | None = None,
) -> dict[str, Any]:
    task_text = read_plan_input(file=file, task=task)
    payload = {
            "cwd": cwd,
            "agent": agent,
            "task_text": task_text,
            # The caller's plan path string, kept as typed; an older executor
            # ignores the field and persists a task without it.
            "source_path": file,
            # The caller's short summary; an older executor ignores the field
            # and the task is persisted without a title.
            "title": title,
            "workflow": workflow,
            "idempotency_key": idempotency_key,
            "provider": provider,
            "model": model,
            "reasoning": reasoning,
            "fast": fast,
    }
    if deliver_from:
        payload["deliver_from"] = deliver_from
    result = remote_call(host, "submit", payload)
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
    if deliver_from and "delivery" not in result:
        raise SnowError(
            "executor_delivery_unsupported",
            f"Task {result.get('task_id')} was created but the executor's"
            " snow-agent ignored --deliver-from (its installed version predates"
            " delivery branches).",
            next_steps=(
                f"Cancel it with 'snow-agent task cancel {result.get('task_id')}'.",
                "Upgrade snow-agent on the execution device ('snow-agent upgrade')"
                " and restart its daemon, then resubmit.",
            ),
            details={"task_id": result.get("task_id")},
        )
    return result


def list_delegations(
    *,
    host: str = "local",
    cwd: str | None = None,
    limit: int | None = None,
    cursor: str | None = None,
    view: str = "queue",
) -> dict[str, Any]:
    """One page of one task list view (queue, failed or history)."""
    result = remote_call(
        host,
        "list",
        {"cwd": cwd, "limit": limit, "cursor": cursor, "type": view},
    )
    if result.get("type") != view:
        # An executor predating the queue/history split answers with the old
        # mixed newest-first list; neither view would match the request.
        raise SnowError(
            "executor_list_type_unsupported",
            "The execution device's snow-agent predates the queue/history"
            " split and cannot serve this list view.",
            next_steps=(
                "Upgrade snow-agent on the execution device ('snow-agent upgrade')"
                " and restart its daemon, then list again.",
            ),
        )
    if "pagination" not in result:  # an older executor without pagination
        result = {
            **result,
            "tasks": result.get("tasks", []),
            "pagination": {"limit": limit or 10, "has_more": False, "next_cursor": None},
        }
    return result


def show_delegation(task_id: str, *, host: str = "local") -> dict[str, Any]:
    return remote_call(host, "show", {"task_id": task_id})


def cancel_delegation(task_id: str, *, host: str = "local") -> dict[str, Any]:
    return remote_call(host, "cancel", {"task_id": task_id})


def resume_delegation(
    task_id: str, *, host: str = "local", deliver_from: str | None = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {"task_id": task_id}
    if deliver_from:
        params["deliver_from"] = deliver_from
    return remote_call(host, "resume", params)


def append_delegation(task_id: str, *, message: str, host: str = "local") -> dict[str, Any]:
    from ..task_addenda import validate_message

    validate_message(message)
    return remote_call(host, "append", {"task_id": task_id, "message": message})


def pause_delegation(task_id: str, *, host: str = "local") -> dict[str, Any]:
    return remote_call(host, "pause", {"task_id": task_id})


def delete_delegation(task_id: str, *, host: str = "local") -> dict[str, Any]:
    return remote_call(host, "delete", {"task_id": task_id})


def delegate_targets(*, host: str = "local") -> list[dict[str, Any]]:
    result = remote_call(host, "targets", {})
    return result["targets"]


def delegate_config(agent: str) -> dict[str, Any]:
    """Inspect defaults locally, without probing the harness or contacting the daemon."""
    from ..agent_adapters import validate_agent_name
    from ..config import resolve_config_dir
    from ..task_config import inspect_task_config

    validate_agent_name(agent)
    return inspect_task_config(resolve_config_dir(), agent)


def delegate_models(agent: str, *, host: str = "local") -> dict[str, Any]:
    """The execution device's provider/model/reasoning catalog for one agent."""
    result = remote_call(host, "models", {"agent": agent})
    return result["catalog"]


def report_stage(
    task_id: str,
    stage: str,
    evidence_file: str | None = None,
    summary: str | None = None,
) -> dict[str, Any]:
    return client_report(task_id, stage, evidence_file, summary=summary)
