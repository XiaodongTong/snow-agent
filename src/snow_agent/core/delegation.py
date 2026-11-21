"""Delegation core: submission, queueing, queries, cancel/resume and the
crash-verification decision table.

Business rules live here so the CLI, the daemon and the worker share one
implementation. The project queue key is the execution-side realpath of the
project directory plus this device's persistent identity; FIFO order is the
database sequence, never a client clock.
"""

from __future__ import annotations

import importlib.metadata
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

from . import agent_adapters, task_contract, task_git, task_ipc
from .errors import SnowError
from .model_selection import ModelSelection, read_selection, validate_for_agent, write_selection
from .task_store import (
    STAGES,
    TaskStore,
    device_id,
    sha256_hex,
)
from .util import group_alive, process_alive, process_start_time

WORKFLOW = "coding"
FREE_WORKFLOW = "free"
WORKFLOWS = (WORKFLOW, FREE_WORKFLOW)
# Earlier releases named the coding workflow "code-change". Stored task rows
# and callers on older versions (paired devices) still send that value.
LEGACY_WORKFLOW_NAMES = {"code-change": WORKFLOW}
MAX_MISSING_REPORTS = 2
REPORT_GRACE_S = 10.0
POLL_INTERVAL_S = 1.0

_STAGE_HINTS = {
    "preflight": (
        "Preflight: checking git baselines; changes already in the worktree are"
        " committed by the agent before implementation starts."
    ),
    "implement": "The agent is calibrating the plan and implementing; stage report pending.",
    "commit": "The agent is reporting a commit message for Snow to commit.",
    "finalize": "Snow is verifying commits and workspace state before completion.",
}
_FREE_RUNNING_HINT = (
    "The agent is running the submitted prompt. This free delegation does not"
    " check the worktree or create a git commit."
)


def is_free_workflow(workflow: str | None) -> bool:
    """True when the task is delegation only, with no commit pipeline."""
    return workflow == FREE_WORKFLOW


def normalize_workflow(workflow: str | None) -> str | None:
    """Current workflow name; maps the legacy ``code-change`` to ``coding``."""
    if workflow is None:
        return None
    return LEGACY_WORKFLOW_NAMES.get(workflow, workflow)


# ---- submission ---------------------------------------------------------------


def normalize_project(cwd: str) -> str:
    """Execution-side realpath of the project directory."""
    path = Path(cwd).expanduser()
    try:
        resolved = path.resolve()
    except OSError as err:
        raise SnowError(
            "invalid_cwd",
            f"The project directory {cwd!r} could not be resolved.",
            next_steps=("Check the --cwd path on the execution host.",),
        ) from err
    if not resolved.is_dir():
        raise SnowError(
            "invalid_cwd",
            f"The project directory {str(resolved)!r} does not exist or is not a directory.",
            next_steps=("Check the --cwd path on the execution host.",),
        )
    return str(resolved)


def submit_task(
    *,
    cwd: str,
    agent: str,
    input_text: str,
    workflow: str | None = None,
    idempotency_key: str | None = None,
    selection: ModelSelection | None = None,
    store: TaskStore | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Persist one queued task and return its public view."""
    effective_store = store or TaskStore()
    effective_store.init()
    effective_workflow = normalize_workflow(workflow) or WORKFLOW
    if effective_workflow not in WORKFLOWS:
        raise SnowError(
            "unsupported_workflow",
            f"Workflow {effective_workflow!r} is not supported. Built-in workflows"
            f" are {WORKFLOW!r} and {FREE_WORKFLOW!r}.",
            next_steps=(
                "Pass --workflow coding for the implement-and-commit pipeline.",
                "Pass --workflow free to hand the prompt to the agent without a commit.",
            ),
        )
    agent_adapters.validate_agent_name(agent)
    effective_selection = selection or ModelSelection()
    validate_for_agent(agent, effective_selection)
    raw = input_text.encode("utf-8")
    task_contract.load_input_text(raw)  # validates emptiness/size/UTF-8
    project_key = normalize_project(cwd)
    input_sha = sha256_hex(raw)
    key = idempotency_key or request_id
    if not key:
        raise SnowError(
            "invalid_arguments",
            "Submission needs an idempotency key or a transport request id.",
            next_steps=("Retry the original request unchanged to keep deduplication.",),
        )
    fingerprint_material = (
        project_key, agent, effective_workflow, input_sha, effective_selection.canonical()
    )
    fingerprint = sha256_hex("\x00".join(fingerprint_material).encode("utf-8"))
    # Requests recorded before the rename hashed the legacy workflow name.
    legacy_fingerprints = {
        sha256_hex(
            "\x00".join(
                (project_key, agent, legacy, input_sha, effective_selection.canonical())
            ).encode("utf-8")
        )
        for legacy, current in LEGACY_WORKFLOW_NAMES.items()
        if current == effective_workflow
    }
    existing = effective_store.request_for_key(key)
    if existing is not None:
        if existing["fingerprint"] != fingerprint and (
            existing["fingerprint"] not in legacy_fingerprints
        ):
            raise SnowError(
                "idempotency_conflict",
                f"The idempotency key {key!r} was already used with a different"
                " request.",
                next_steps=(
                    "Keep one key per logical submission, or reuse the exact same"
                    " input to retrieve the original task.",
                ),
            )
        return task_view(effective_store.get_task(existing["task_id"]), store=effective_store)
    task = effective_store.create_task(
        project_key=project_key,
        agent=agent,
        workflow=effective_workflow,
        input_path="",  # filled below once the task id exists
        input_sha256=input_sha,
        idempotency_key=key,
        fingerprint=fingerprint,
    )
    task_dir = effective_store.create_task_layout(task["task_id"])
    input_path = task_dir / "input.md"
    try:
        fd = os.open(input_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
    except OSError as write_err:
        effective_store.update_task(task["task_id"], state="cancelled")
        effective_store.delete_request(key)  # same key must be able to retry
        raise SnowError(
            "task_input_write_failed",
            f"The task input snapshot could not be written under {str(task_dir)!r}.",
            next_steps=("Check permissions of the snow-agent config directory.",),
        ) from write_err
    write_selection(task_dir, effective_selection)
    effective_store.update_task(task["task_id"], input_path=str(input_path))
    task["input_path"] = str(input_path)
    return task_view(task, store=effective_store)


# ---- queue views --------------------------------------------------------------


def queue_position(store: TaskStore, task: dict[str, Any]) -> int | None:
    """0 while running; otherwise the position within the project queue."""
    active = list(store.project_active_tasks(task["project_key"]))
    ordered = sorted(active, key=lambda item: item["seq"])
    ids = [item["task_id"] for item in ordered]
    if task["task_id"] not in ids:
        return None
    return ids.index(task["task_id"])


def blocking_task(store: TaskStore, task: dict[str, Any]) -> str | None:
    """The active earlier task that holds this project's execution right."""
    active = store.project_active_tasks(task["project_key"])
    earlier = [
        item
        for item in active
        if item["seq"] < task["seq"]
    ]
    if not earlier:
        return None
    return min(earlier, key=lambda item: item["seq"])["task_id"]


def _session_view(store: TaskStore, task: dict[str, Any]) -> dict[str, Any] | None:
    if not task.get("session_id"):
        return None
    viewer_cmd, view_hint = agent_adapters.native_viewer(task["agent"], task["session_id"])
    return {
        "id": task["session_id"],
        "device": device_id(store.base_dir),
        "native_viewer": viewer_cmd,
        "view_hint": view_hint,
    }


def _validation_view(store: TaskStore, task_id: str) -> list[dict[str, Any]]:
    report = store.latest_report(task_id, "implemented")
    if report is None:
        return []
    try:
        data = task_contract.read_evidence_file(Path(report["evidence_path"]))
    except SnowError:
        return []
    if data.get("tests_passed") is True:
        return [{"source": "agent", "status": "passed", "summary": data.get("tests")}]
    # Historical independent-test records remain readable.
    return [
        {**step["detail"], "source": "snow",
         "status": "passed" if step["detail"].get("exit_code") == 0 else "failed"}
        for step in store.steps_for(task_id, kind="validation_result")
    ]


def _preflight_commits_view(store: TaskStore, task_id: str) -> list[dict[str, Any]]:
    """Commits the agent made at preflight for changes that already existed."""
    commits: list[dict[str, Any]] = []
    for step in store.steps_for(task_id, kind="pending_commit_checked"):
        for record in step["detail"].get("commits") or []:
            commits.append(
                {"repo": record["repo"], "parent": record["parent"], "head": record["head"]}
            )
    return commits


def _commits_view(store: TaskStore, task_id: str) -> list[dict[str, Any]]:
    commits: list[dict[str, Any]] = []
    for step in store.steps_for(task_id):
        if step["kind"] == "commit_done":
            commits.append(
                {
                    "repo": step["detail"]["repo"],
                    "parent": step["detail"]["parent"],
                    "head": step["detail"]["head"],
                }
            )
        elif step["kind"] == "no_change":
            commits.append({"repo": step["detail"]["repo"], "no_change": True})
    return commits


def _error_view(task: dict[str, Any]) -> dict[str, Any] | None:
    if not task.get("blocked_reason"):
        return None
    detail = {}
    if task.get("blocked_detail"):
        try:
            detail = json.loads(task["blocked_detail"])
        except json.JSONDecodeError:
            detail = {}
    return {
        "code": task["blocked_reason"],
        "message": detail.pop("message", task["blocked_reason"]),
        "details": detail,
    }


def _next_steps(task: dict[str, Any], blocked_by: str | None) -> list[str]:
    steps: list[str] = []
    if task["state"] == "queued" and blocked_by:
        steps.append(
            f"This project's queue is held by task {blocked_by};"
            " check it with 'snow-agent task show"
            f" {blocked_by}'."
        )
    elif task["state"] == "blocked" and task.get("blocked_reason") == "worktree_not_clean":
        steps.append(
            "The agent did not commit the changes already in a repository worktree."
            " Snow will not reset or clean them, and the task is not cancelled."
            " Commit or stash those changes yourself; once every worktree is"
            " clean the daemon continues the task automatically. Or run"
            " 'snow-agent task resume"
            f" {task['task_id']}'."
        )
    elif task["state"] == "blocked":
        steps.append(
            "Fix the reported blocker, then run 'snow-agent task resume"
            f" {task['task_id']}' to continue from the verified stage."
        )
    elif task["state"] == "unknown":
        steps.append(
            "Run 'snow-agent task resume"
            f" {task['task_id']}' after checking processes and the workspace;"
            " resume first verifies the recorded facts."
        )
    elif task["state"] == "running":
        if is_free_workflow(task.get("workflow")):
            steps.append(_FREE_RUNNING_HINT)
        else:
            steps.append(_STAGE_HINTS.get(task["stage"], "Task is running."))
        steps.append("Poll this task again later; state is persisted server-side.")
    elif task["state"] == "completed":
        if is_free_workflow(task.get("workflow")):
            steps.append(
                "The free delegation finished. Snow did not create a git commit;"
                " any file the agent wrote is the output the prompt asked for."
            )
        else:
            steps.append("The task finished; its commits are recorded in the commits field.")
    elif (
        task["state"] == "cancelled"
        and task.get("stage") == "preflight"
        and task.get("blocked_reason") == "worktree_not_clean"
    ):
        steps.append(
            "This preflight stop is recoverable. Snow does not reset or clean"
            " the workspace. After every repository worktree is clean, run"
            " 'snow-agent task resume"
            f" {task['task_id']}' to continue the same task."
        )
    elif task["state"] == "cancelled":
        steps.append("The task is cancelled; submit a new task to redo the work.")
    return steps


def task_view(
    task: dict[str, Any],
    *,
    store: TaskStore | None = None,
    include_summary: bool = True,
) -> dict[str, Any]:
    """The unified public view of one task (list rows use the short form)."""
    view: dict[str, Any] = {
        "task_id": task["task_id"],
        "seq": task["seq"],
        "host": "local",
        "project": task["project_key"],
        "agent": task["agent"],
        "workflow": normalize_workflow(task["workflow"]),
        "state": task["state"],
        "stage": task["stage"],
    }
    if not include_summary:
        return view
    effective_store = store or TaskStore()
    blocked_by = blocking_task(effective_store, task)
    view.update(
        {
            "queue_position": queue_position(effective_store, task),
            "blocked_by": (
                blocked_by if task["state"] in ("queued", "blocked", "unknown") else None
            ),
            "session": _session_view(effective_store, task),
            "plan_adjustments": _adjustments_view(effective_store, task),
            "validation": _validation_view(effective_store, task["task_id"]),
            "preflight_commits": _preflight_commits_view(effective_store, task["task_id"]),
            "commits": _commits_view(effective_store, task["task_id"]),
            "error": _error_view(task),
            "next_steps": _next_steps(task, blocked_by),
        }
    )
    requested = read_selection(effective_store.task_dir(task["task_id"]))
    if not requested.is_empty():
        view["model_selection_request"] = requested.to_json()
    if task["agent"] == "zcode":
        try:
            selection = json.loads(
                (effective_store.task_dir(task["task_id"]) / "zcode-model.json").read_text()
            )
            view["model_selection"] = {
                key: selection[key] for key in
                ("source_provider", "provider", "model", "reasoning", "start_status")
                if isinstance(selection.get(key), str)
            }
        except (OSError, ValueError, TypeError, AttributeError):
            pass
    return view


def _adjustments_view(store: TaskStore, task: dict[str, Any]) -> dict[str, Any] | None:
    report = store.latest_report(task["task_id"], "implemented")
    if report is None:
        return None
    try:
        data = json.loads(Path(report["evidence_path"]).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return {
        "summary": data.get("plan_adjustments"),
        "file": data.get("plan_adjustments_file"),
        "no_change": data.get("no_change"),
    }


def list_tasks(
    *, cwd: str | None = None, store: TaskStore | None = None
) -> list[dict[str, Any]]:
    effective_store = store or TaskStore()
    project_key = normalize_project(cwd) if cwd else None
    tasks = effective_store.list_tasks(project_key)
    return [task_view(task, store=effective_store) for task in tasks]


def show_task(task_id: str, *, store: TaskStore | None = None) -> dict[str, Any]:
    effective_store = store or TaskStore()
    return task_view(effective_store.get_task(task_id), store=effective_store)


# ---- cancel / resume ----------------------------------------------------------


def cancel_task(task_id: str, *, store: TaskStore | None = None) -> dict[str, Any]:
    """Cancel a queued task directly; for live tasks record the intent."""
    effective_store = store or TaskStore()
    task = effective_store.get_task(task_id)
    if task["state"] == "queued":
        if effective_store.cancel_queued_task(task_id):
            return {"task_id": task_id, "state": "cancelled", "cancelled_now": True}
        task = effective_store.get_task(task_id)  # claimed meanwhile; fall through
    if task["state"] in ("completed", "cancelled"):
        raise SnowError(
            "invalid_task_state",
            f"Task {task_id} is already {task['state']}; cancellation does not apply.",
            next_steps=("Run 'snow-agent task show" f" {task_id}' for its final result.",),
        )
    effective_store.update_task(task_id, cancel_requested=1)
    return {
        "task_id": task_id,
        "state": task["state"],
        "cancelled_now": False,
        "note": (
            "Cancellation intent recorded; the worker stops the agent, verifies"
            " writes stopped and finishes the cancellation."
        ),
    }


def _worktree_preflight_stop(task: dict[str, Any]) -> bool:
    """Preflight stopped because a repository worktree had uncommitted changes."""
    return (
        task.get("stage") == "preflight"
        and task.get("blocked_reason") == "worktree_not_clean"
    )


def resume_task(task_id: str, *, store: TaskStore | None = None) -> dict[str, Any]:
    """Verify a blocked/unknown task and requeue it at the verified stage.

    A preflight task stopped for ``worktree_not_clean`` is also resumable after
    it was cancelled: cancellation is not a dead end for that condition. Resume
    still refuses to continue while any repository worktree is dirty, and it
    never resets or cleans the workspace.
    """
    effective_store = store or TaskStore()
    task = effective_store.get_task(task_id)
    if task["state"] in ("queued", "running"):
        raise SnowError(
            "invalid_task_state",
            f"Task {task_id} is {task['state']}; resume applies to blocked or"
            " unknown tasks.",
            next_steps=("Poll 'snow-agent task show" f" {task_id}' instead.",),
        )
    worktree_stop = _worktree_preflight_stop(task)
    if task["state"] in ("completed", "cancelled") and not (
        worktree_stop and task["state"] == "cancelled"
    ):
        raise SnowError(
            "invalid_task_state",
            f"Task {task_id} is {task['state']}; completed or cancelled tasks are"
            " never restarted.",
            next_steps=("Submit a new task to redo the work.",),
        )
    # Explicit cancel must not turn this resume into a cancellation finish.
    # The command continues the same task once the worktrees are clean.
    verdict_task = task
    if worktree_stop and task.get("cancel_requested"):
        verdict_task = dict(task)
        verdict_task["cancel_requested"] = False
    verdict = verify_task(verdict_task, store=effective_store)
    if verdict["action"] == "blocked":
        raise SnowError(
            "resume_not_ready",
            f"Verification cannot continue task {task_id}: {verdict['reason']}.",
            next_steps=verdict.get("next_steps") or (),
            details=verdict.get("detail"),
        )
    effective_store.requeue_task(task_id, stage=verdict.get("stage", task["stage"]))
    fields: dict[str, Any] = {"resume_granted": 1}
    if worktree_stop:
        fields["blocked_reason"] = None
        fields["blocked_detail"] = None
        fields["cancel_requested"] = 0
    effective_store.update_task(task_id, **fields)
    return {
        "task_id": task_id,
        "state": "queued",
        "stage": verdict.get("stage", task["stage"]),
        "verification": verdict,
    }


# ---- crash verification (shared by daemon recovery and resume) -----------------


def attempt_agent_alive(
    store: TaskStore, task: dict[str, Any]
) -> tuple[dict[str, Any] | None, bool]:
    active = store.active_attempt(task["task_id"], task["stage"])
    if active is None:
        return None, False
    pid = active.get("agent_pid")
    return active, bool(pid) and (
        process_alive(pid, active.get("agent_started_at"))
        or (process_start_time(pid) is None and group_alive(int(pid)))
    )


def _blocked_pgid(task: dict[str, Any]) -> int | None:
    """Process group id persisted when write-stop verification timed out."""
    raw = task.get("blocked_detail")
    if not raw:
        return None
    try:
        detail = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(detail, dict):
        return None
    pgid = detail.get("pgid")
    try:
        return int(pgid) if pgid is not None else None
    except (TypeError, ValueError):
        return None


def _missing_report_budget_left(store: TaskStore, task_id: str, stage: str) -> bool:
    return store.consecutive_missing_reports(task_id, stage) < MAX_MISSING_REPORTS


def _git_recovery(store: TaskStore, task: dict[str, Any]) -> list[dict[str, Any]]:
    """Match persisted commit intents against actual git (crash recovery).

    A unique object-graph match is accepted even if the branch has moved on;
    finalization re-verifies HEAD and blocks on any discrepancy.
    """
    matched: list[dict[str, Any]] = []
    for step in store.steps_for(task["task_id"], kind="commit_intent"):
        intent = step["detail"]
        if any(
            done["detail"]["repo"] == intent["repo"]
            for done in store.steps_for(task["task_id"], kind="commit_done")
        ):
            continue  # already recorded; never double-record
        try:
            heads = task_git.find_matching_commit(
                Path(intent["repo"]), intent["parent"], intent["candidate_tree"]
            )
        except SnowError:
            continue
        if len(heads) == 1:
            matched.append(
                {
                    "repo": intent["repo"],
                    "parent": intent["parent"],
                    "head": heads[0],
                    "candidate_tree": intent["candidate_tree"],
                }
            )
    return matched


def _worktree_recovery_steps(task_id: str) -> tuple[str, ...]:
    return (
        "The agent did not commit the existing changes. Commit or stash them"
        " yourself; Snow never resets or cleans a workspace. Once every"
        " repository worktree is clean, the daemon continues a blocked task"
        f" automatically. You can also run 'snow-agent task resume {task_id}'.",
    )


def _recover_worktree_not_clean(task: dict[str, Any]) -> dict[str, Any]:
    """Stay blocked while any managed worktree is dirty; requeue preflight when clean.

    Read-only. A dirty nested repository blocks the whole task so Snow cannot
    clobber unrelated user changes, but the block is transient: it clears
    without a new submission once those changes are gone.
    """
    task_id = task["task_id"]
    try:
        dirty = task_git.dirty_worktrees(Path(task["project_key"]))
    except SnowError as err:
        return {
            "action": "blocked",
            "reason": "worktree_not_clean",
            "detail": {"message": err.message, "code": err.code, **err.details},
            "next_steps": err.next_steps or _worktree_recovery_steps(task_id),
        }
    if dirty:
        shown = ", ".join(item["repo"] for item in dirty[:5])
        return {
            "action": "blocked",
            "reason": "worktree_not_clean",
            "detail": {
                "message": (
                    "Repository worktrees still have uncommitted changes: "
                    f"{shown}."
                ),
                "repos": dirty,
            },
            "next_steps": _worktree_recovery_steps(task_id),
        }
    return {
        "action": "requeue",
        "stage": "preflight",
        "reason": "worktrees are clean; preflight can run again",
    }


def _verify_free_task(task: dict[str, Any], *, store: TaskStore) -> dict[str, Any]:
    """Recovery for a free delegation. Never selects the commit stage.

    A free task hands the prompt to the agent and finishes when that process
    exits successfully. Crash recovery re-runs or re-attaches that round; it
    does not promote the task into the coding commit pipeline.
    """
    stage = task["stage"]
    if stage == "validate":
        stage = "implement"
    if stage == "commit":
        return {
            "action": "requeue",
            "stage": "finalize",
            "reason": "free workflow does not commit",
        }
    if stage not in STAGES:
        return {"action": "blocked", "reason": f"unknown stage {stage!r}"}

    if task["state"] == "running":
        if process_alive(task.get("worker_pid"), task.get("worker_started_at")):
            return {"action": "hold", "reason": "worker process is alive"}
        attempt, agent_alive = attempt_agent_alive(store, task)
        if agent_alive and attempt is not None:
            resume_stage = "implement" if stage in ("commit", "finalize") else stage
            return {
                "action": "requeue",
                "stage": resume_stage,
                "reason": "worker died while the agent is still running; the next"
                " worker re-attaches and observes the same round",
            }
        if stage == "finalize":
            return {
                "action": "requeue",
                "stage": "finalize",
                "reason": "free workflow finishes without a commit",
            }
        if stage == "preflight":
            return {
                "action": "requeue",
                "stage": "preflight",
                "reason": "free preflight does not check the worktree",
            }
        return {
            "action": "requeue",
            "stage": "implement",
            "reason": "free workflow runs the prompt again; it does not commit",
        }

    if task.get("cancel_requested"):
        return {
            "action": "requeue",
            "stage": "finalize" if stage == "commit" else stage,
            "reason": "cancellation finish for a free delegation",
        }
    attempt, agent_alive = attempt_agent_alive(store, task)
    if agent_alive and attempt is not None:
        return {
            "action": "blocked",
            "reason": "agent_process_alive",
            "detail": {"agent_pid": attempt.get("agent_pid")},
            "next_steps": (
                "Wait for the agent process to exit or stop it yourself, then"
                " resume again for verification.",
            ),
        }
    blocked_pgid = _blocked_pgid(task)
    if blocked_pgid is not None and group_alive(blocked_pgid):
        return {
            "action": "blocked",
            "reason": "agent_process_alive",
            "detail": {"pgid": blocked_pgid},
            "next_steps": (
                "Wait for the agent process group to exit or stop it yourself,"
                " then resume again for verification.",
            ),
        }
    if stage == "finalize":
        return {
            "action": "requeue",
            "stage": "finalize",
            "reason": "free workflow finishes without a commit",
        }
    return {
        "action": "requeue",
        "stage": "implement" if stage != "preflight" else "preflight",
        "reason": "resume the free delegation; Snow does not commit",
    }


def verify_task(task: dict[str, Any], *, store: TaskStore | None = None) -> dict[str, Any]:
    """The recovery decision table for one task.

    Returns ``{action, stage?, reason?, detail?, next_steps?}`` where action is
    one of ``hold`` (owner alive), ``requeue`` (continue at a stage),
    ``blocked`` (needs human verification first).
    """
    effective_store = store or TaskStore()
    if is_free_workflow(task.get("workflow")):
        return _verify_free_task(task, store=effective_store)
    task_id = task["task_id"]
    stage = task["stage"]
    if stage == "validate":
        stage = "commit" if task_ipc.implementation_ready(effective_store, task_id) else "implement"
    if stage not in STAGES:
        return {"action": "blocked", "reason": f"unknown stage {stage!r}"}

    if task["state"] == "running":
        if process_alive(task.get("worker_pid"), task.get("worker_started_at")):
            return {"action": "hold", "reason": "worker process is alive"}
        attempt, agent_alive = attempt_agent_alive(effective_store, task)
        if agent_alive and attempt is not None:
            return {
                "action": "requeue",
                "stage": stage,
                "reason": "worker died while the agent is still running; the next"
                " worker re-attaches and observes the same round",
            }
        if stage == "preflight":
            return {"action": "requeue", "stage": "preflight", "reason": "preflight is idempotent"}
        if stage == "implement":
            if task_ipc.implementation_ready(effective_store, task_id):
                return {
                    "action": "requeue",
                    "stage": "commit",
                    "reason": "implementation report is persisted; continue with"
                    " the commit stage",
                }
            if not effective_store.attempts_for(task_id, "implement"):
                return {
                    "action": "requeue",
                    "stage": "implement",
                    "reason": "no agent round ever started; restart the stage",
                }
            if task.get("session_id") and _missing_report_budget_left(
                effective_store, task_id, "implement"
            ):
                return {
                    "action": "requeue",
                    "stage": "implement",
                    "reason": "agent stopped without a stage report; resume the same"
                    " session for a missing-report round",
                }
            return {
                "action": "blocked",
                "reason": "missing_report",
                "detail": {"stage": "implement", "session": task.get("session_id")},
            }
        if stage == "commit":
            if effective_store.latest_report(task_id, "committed") is not None:
                return {
                    "action": "requeue",
                    "stage": "finalize",
                    "reason": "commit report is persisted; continue with finalization",
                }
            recovered = _git_recovery(effective_store, task)
            if recovered:
                for record in recovered:
                    effective_store.add_step(
                        task_id, "commit", "commit_done", record
                    )
                return {
                    "action": "requeue",
                    "stage": "finalize",
                    "reason": "a unique commit matching the persisted intent was"
                    " found in git",
                    "detail": {"recovered": recovered},
                }
            if not effective_store.attempts_for(task_id, "commit"):
                return {
                    "action": "requeue",
                    "stage": "commit",
                    "reason": "no commit round ever started; restart the stage",
                }
            if task.get("session_id") and _missing_report_budget_left(
                effective_store, task_id, "commit"
            ):
                return {
                    "action": "requeue",
                    "stage": "commit",
                    "reason": "agent stopped without the committed report; resume"
                    " the same session for a missing-report round",
                }
            return {
                "action": "blocked",
                "reason": "missing_report",
                "detail": {"stage": "commit", "session": task.get("session_id")},
            }
        if stage == "finalize":
            return {"action": "requeue", "stage": "finalize", "reason": "finalize is Snow-side"}

    # blocked / unknown: resume-side verification
    if (
        stage == "preflight"
        and task.get("blocked_reason") == "worktree_not_clean"
        and not task.get("cancel_requested")
    ):
        return _recover_worktree_not_clean(task)
    if task.get("cancel_requested"):
        return {
            "action": "requeue",
            "stage": stage,
            "reason": "cancellation finish: verify writes stopped, check the"
            " workspace, then close the task as cancelled",
        }
    attempt, agent_alive = attempt_agent_alive(effective_store, task)
    if agent_alive and attempt is not None:
        return {
            "action": "blocked",
            "reason": "agent_process_alive",
            "detail": {"agent_pid": attempt.get("agent_pid")},
            "next_steps": (
                "Wait for the agent process to exit or stop it yourself, then"
                " resume again for verification.",
            ),
        }
    # Worker records the process group id when write-stop verification times
    # out; the attempt pid may already be gone while a child keeps the group
    # alive, so also hold on the persisted pgid.
    blocked_pgid = _blocked_pgid(task)
    if blocked_pgid is not None and group_alive(blocked_pgid):
        return {
            "action": "blocked",
            "reason": "agent_process_alive",
            "detail": {"pgid": blocked_pgid},
            "next_steps": (
                "Wait for the agent process group to exit or stop it yourself,"
                " then resume again for verification.",
            ),
        }
    if stage == "finalize":
        if task.get("blocked_reason") in ("commit_hash_mismatch", "invalid_evidence"):
            return {
                "action": "requeue",
                "stage": "commit",
                "reason": "the committed report does not match Snow's records;"
                " resume the same session to report the commit message"
                " (the controlled commit is idempotent)",
            }
        return {"action": "requeue", "stage": "finalize", "reason": "finalize is Snow-side"}
    if stage == "preflight":
        return {"action": "requeue", "stage": "preflight", "reason": "preflight is idempotent"}
    if stage == "implement":
        if task_ipc.implementation_ready(effective_store, task_id):
            return {"action": "requeue", "stage": "commit", "reason": "report persisted"}
        if task.get("session_id"):
            return {
                "action": "requeue",
                "stage": "implement",
                "reason": "resume the same session and request the missing report",
            }
        if task.get("blocked_reason") == "stage_deadline":
            return {
                "action": "requeue",
                "stage": "implement",
                "reason": "open a new session to continue the interrupted implementation",
            }
        return {"action": "blocked", "reason": "no_session_to_resume"}
    if stage == "commit":
        if effective_store.latest_report(task_id, "committed") is not None:
            return {"action": "requeue", "stage": "finalize", "reason": "report persisted"}
        recovered = _git_recovery(effective_store, task)
        if recovered:
            for record in recovered:
                effective_store.add_step(task_id, "commit", "commit_done", record)
            return {"action": "requeue", "stage": "finalize", "detail": {"recovered": recovered}}
        if task.get("session_id"):
            return {"action": "requeue", "stage": "commit", "reason": "resume the commit round"}
        return {"action": "blocked", "reason": "no_session_to_resume"}
    return {"action": "blocked", "reason": f"unverifiable stage {stage!r}"}


# ---- targets ------------------------------------------------------------------


def targets(*, store: TaskStore | None = None) -> list[dict[str, Any]]:
    """Probe every delivered adapter on this device."""
    _ = store  # probes are device-level; the store is not consulted
    results = []
    for agent in agent_adapters.adapter_registry():
        probe_result = agent_adapters.probe_target(agent)
        results.append(probe_result.to_dict())
    return results


def model_catalog(agent: str) -> dict[str, Any]:
    """The device's provider/model/reasoning catalog for one target."""
    return agent_adapters.catalog_for(agent)


# ---- misc helpers used by the worker ------------------------------------------


def cli_invocation() -> list[str]:
    """CLI entry referenced inside agent prompts and generated scripts.

    A released install (wheel from PyPI, ``uv tool install`` / ``pipx``, or a
    non-editable local install) presents the bare ``snow-agent`` command: the
    agent process inherits the worker's environment (adapters spawn with
    ``{**os.environ, ...}``), so the name resolves to the same global entry
    the daemon was started with, and prompts stay portable across machine,
    reinstall and upgrade. A dev checkout (editable install) keeps the
    interpreter-pinned module invocation even when a released shim exists on
    PATH, so report commands run the same dev code as the daemon and stay
    schema-compatible (also what the test harness relies on: a PATH
    ``python3`` cannot import the dev package).
    """
    if not dev_checkout() and shutil.which("snow-agent"):
        return ["snow-agent"]
    return [sys.executable or shutil.which("python3") or "python3", "-m", "snow_agent"]


def dev_checkout() -> bool:
    """True when this process runs the source tree via an editable install.

    Detected from install metadata instead of a config switch: wheel installs
    have no ``direct_url.json`` (or a non-editable one), while PEP 660
    editable installs record ``dir_info.editable = true`` pointing at the
    source tree.
    """
    try:
        dist = importlib.metadata.distribution("snow-agent")
    except importlib.metadata.PackageNotFoundError:
        return True  # bare source tree without any installation
    raw = dist.read_text("direct_url.json")
    if not raw:
        return False
    try:
        return bool(json.loads(raw).get("dir_info", {}).get("editable"))
    except json.JSONDecodeError:
        return False
