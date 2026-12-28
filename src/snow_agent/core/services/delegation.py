"""Delegation services: local task submission, inspection and control."""

from __future__ import annotations

from typing import Any

from .. import delegation
from ..errors import SnowError
from ..model_selection import ModelSelection
from ..task_ipc import client_report
from ..task_store import TaskStore, new_request_id


def _require_daemon(store: TaskStore) -> None:
    from ..daemon_state import running_pid

    if running_pid(store.base_dir) is None:
        raise SnowError(
            "daemon_not_running",
            "The task daemon is not running on this machine, so the task cannot"
            " be scheduled.",
            next_steps=("Run 'snow-agent daemon start' first.",),
        )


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
            next_steps=("Check the path and permissions.",),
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
    workflow: str | None = None,
    idempotency_key: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    reasoning: str | None = None,
    fast: bool = False,
    deliver_from: str | None = None,
) -> dict[str, Any]:
    task_text = read_plan_input(file=file, task=task)
    store = TaskStore()
    _require_daemon(store)
    return delegation.submit_task(
        cwd=cwd,
        agent=agent,
        input_text=task_text,
        title=title,
        workflow=workflow,
        idempotency_key=idempotency_key,
        selection=ModelSelection.from_params(
            provider=provider,
            model=model,
            reasoning=reasoning,
            fast=bool(fast),
        ),
        request_id=new_request_id(),
        store=store,
        source_path=file,
        deliver_from=deliver_from,
    )


def list_delegations(
    *,
    cwd: str | None = None,
    limit: int | None = None,
    cursor: str | None = None,
    view: str = "queue",
) -> dict[str, Any]:
    """One page of one task list view (queue, failed or history)."""
    result = delegation.list_tasks(
        cwd=cwd,
        limit=limit,
        cursor=cursor,
        view=view,
        store=TaskStore(),
    )
    return {
        "tasks": result["tasks"],
        "pagination": result["pagination"],
        "type": result["type"],
    }


def show_delegation(task_id: str) -> dict[str, Any]:
    return delegation.show_task(task_id, store=TaskStore())


def cancel_delegation(task_id: str) -> dict[str, Any]:
    return delegation.cancel_task(task_id, store=TaskStore())


def resume_delegation(
    task_id: str, *, deliver_from: str | None = None,
) -> dict[str, Any]:
    return delegation.resume_task(
        task_id, store=TaskStore(), deliver_from=deliver_from,
    )


def append_delegation(task_id: str, *, message: str) -> dict[str, Any]:
    from ..task_addenda import append_instruction, validate_message

    validate_message(message)
    return append_instruction(TaskStore(), task_id, message)


def pause_delegation(task_id: str) -> dict[str, Any]:
    return delegation.pause_task(task_id, store=TaskStore())


def delete_delegation(task_id: str) -> dict[str, Any]:
    return delegation.delete_task(task_id, store=TaskStore())


def delegate_targets() -> list[dict[str, Any]]:
    return delegation.targets(store=TaskStore())


def delegate_config(agent: str) -> dict[str, Any]:
    """Inspect defaults locally, without probing the harness or contacting the daemon."""
    from ..agent_adapters import validate_agent_name
    from ..config import resolve_config_dir
    from ..task_config import inspect_task_config

    validate_agent_name(agent)
    return inspect_task_config(resolve_config_dir(), agent)


def delegate_models(agent: str) -> dict[str, Any]:
    """This machine's provider/model/reasoning catalog for one agent."""
    return delegation.model_catalog(agent)


def report_stage(
    task_id: str,
    stage: str,
    evidence_file: str | None = None,
    summary: str | None = None,
) -> dict[str, Any]:
    return client_report(task_id, stage, evidence_file, summary=summary)
