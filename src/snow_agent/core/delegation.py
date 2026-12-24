"""Delegation core: submission, queueing, queries, cancel/resume and the
crash-verification decision table.

Submission, retry and crash decisions are shared by the CLI, daemon and
worker. Query and stop entry points forward to their owners. FIFO order
comes from the task store sequence.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from . import (
    agent_adapters,
    task_archive,
    task_contract,
    task_delivery,
    task_git,
    task_ipc,
    task_locks,
)
from .errors import SnowError
from .model_selection import ModelSelection, validate_for_agent, write_selection
from .task_config import task_defaults
from .task_policy import CREDENTIAL_FAST_FAIL_WINDOW_S as CREDENTIAL_FAST_FAIL_WINDOW_S
from .task_policy import CREDENTIAL_RAPID_DELAY_S as CREDENTIAL_RAPID_DELAY_S
from .task_policy import DEFAULT_RETRY_DELAYS_S as DEFAULT_RETRY_DELAYS_S
from .task_policy import FREE_WORKFLOW as FREE_WORKFLOW
from .task_policy import LEGACY_WORKFLOW_NAMES
from .task_policy import MAX_MISSING_REPORTS as MAX_MISSING_REPORTS
from .task_policy import MAX_RAPID_CREDENTIAL_FAILURES as MAX_RAPID_CREDENTIAL_FAILURES
from .task_policy import MAX_TASK_ATTEMPTS as MAX_TASK_ATTEMPTS
from .task_policy import NON_RETRYABLE_REASONS as NON_RETRYABLE_REASONS
from .task_policy import POLL_INTERVAL_S as POLL_INTERVAL_S
from .task_policy import REPORT_GRACE_S as REPORT_GRACE_S
from .task_policy import RETRY_DELAYS_S as RETRY_DELAYS_S
from .task_policy import VERIFY_BLOCK_REASONS as VERIFY_BLOCK_REASONS
from .task_policy import WORKFLOW as WORKFLOW
from .task_policy import WORKFLOWS as WORKFLOWS
from .task_policy import env_float as env_float
from .task_policy import is_free_workflow as is_free_workflow
from .task_policy import is_rapid_credential_failure as is_rapid_credential_failure
from .task_policy import normalize_project as normalize_project
from .task_policy import normalize_workflow as normalize_workflow
from .task_queries import LIST_VIEW_TYPES as LIST_VIEW_TYPES
from .task_queries import archived_task_view as archived_task_view
from .task_queries import blocking_task as blocking_task
from .task_queries import list_tasks as list_tasks
from .task_queries import queue_position as queue_position
from .task_queries import show_task as show_task
from .task_queries import task_view as task_view
from .task_queries import workspace_occupied_hint as workspace_occupied_hint
from .task_stop import STOP_VERIFY_TIMEOUT_S as STOP_VERIFY_TIMEOUT_S
from .task_stop import _blocked_pgid
from .task_stop import agent_groups_stopped as agent_groups_stopped
from .task_stop import cancel_task as cancel_task
from .task_stop import complete_stop as complete_stop
from .task_stop import delete_task as delete_task
from .task_stop import execute_stop as execute_stop
from .task_stop import pause_task as pause_task
from .task_stop import pending_stop_action as pending_stop_action
from .task_stop import rollback_task_changes as rollback_task_changes
from .task_stop import stop_task_agents as stop_task_agents
from .task_stop import wait_groups_stopped as wait_groups_stopped
from .task_store import (
    STAGES,
    TERMINAL_STATES,
    TaskStore,
    sha256_hex,
)
from .util import group_alive, process_alive, process_start_time

MAX_TITLE_LENGTH = 49


def _submit_workspace_occupancy(store: TaskStore, task: dict[str, Any]) -> dict[str, Any] | None:
    """Best-effort probe: is this task's workspace held by another config directory?

    Runs whenever a submission is answered so the caller learns immediately
    that the task will wait for a foreign task instead of apparently idling.
    Never raises; a failed probe simply reports nothing.
    """
    project_key = task["project_key"]
    keys: list[tuple[str, str]] = [("proj", project_key)]
    if not is_free_workflow(task.get("workflow")):
        keys += [
            ("repo", target["common_dir"])
            for target in store.delivery_targets(task["task_id"])
            if target.get("common_dir")
        ]
    try:
        for kind, key in keys:
            found = task_locks.held_holder(kind, key, legacy_dir=store.locks_dir)
            if found is None:
                continue
            occupancy = task_locks.foreign_occupancy(
                found[0], project_key, found[1], store.base_dir
            )
            if occupancy is not None:
                return occupancy
    except Exception:  # noqa: BLE001 - an occupancy probe never blocks submission
        return None
    return None


def _submit_view(task: dict[str, Any], store: TaskStore) -> dict[str, Any]:
    """The task view answering a submission, naming a foreign workspace holder.

    A fresh submission and an idempotent retry get the same answer. The task
    view already reports a holder recorded by a losing worker; only a queued
    task without such a record is probed here.
    """
    view = task_view(task, store=store)
    if task["state"] == "queued" and view.get("workspace_occupied") is None:
        occupied = _submit_workspace_occupancy(store, task)
        if occupied is not None:
            view["workspace_occupied"] = occupied
            view["next_steps"] = [
                *(view.get("next_steps") or []),
                workspace_occupied_hint(occupied),
            ]
    return view


def normalize_task_title(title: str | None) -> str | None:
    """Normalize one task title, or pass ``None`` through untouched.

    Every whitespace run (spaces, tabs, newlines, carriage returns) collapses
    to a single space and the ends are stripped, so multi-line input becomes
    one line. ``None`` keeps its value for internal callers and older paired
    clients that predate the field; a result that is empty or reaches 50
    characters is a structured error.
    """
    if title is None:
        return None
    normalized = " ".join(str(title).split())
    if not normalized or len(normalized) > MAX_TITLE_LENGTH:
        raise SnowError(
            "invalid_task_title",
            "The task title must be a non-empty single line of fewer than 50"
            " characters.",
            next_steps=(
                "Summarize what the task should do in one short line and pass"
                " it with --title.",
            ),
        )
    return normalized


# ---- submission ---------------------------------------------------------------


def submit_task(
    *,
    cwd: str,
    agent: str,
    input_text: str,
    title: str | None = None,
    workflow: str | None = None,
    idempotency_key: str | None = None,
    selection: ModelSelection | None = None,
    store: TaskStore | None = None,
    request_id: str | None = None,
    source_path: str | None = None,
    deliver_from: str | None = None,
) -> dict[str, Any]:
    """Persist one queued task and return its public view.

    ``source_path`` is the caller's plan path string from ``--file``, kept
    exactly as typed; inline ``--task`` input leaves it NULL. The internal
    snapshot path (``input_path``) is never exposed as the plan source.
    ``title`` is the caller's short summary; ``None`` keeps the value for
    internal callers and older paired clients, and a present title joins the
    idempotency fingerprint. ``deliver_from`` is the workspace whose checked-out
    branch receives coding commits when ``cwd`` is an isolation directory.
    """
    effective_store = store or TaskStore()
    effective_store.init()
    effective_title = normalize_task_title(title)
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
    if effective_title is not None:
        # A titled submission fingerprints the title too; untitled material
        # stays byte-identical to the pre-title computation so existing
        # idempotency keys never drift.
        fingerprint_material = (*fingerprint_material, effective_title)
    if deliver_from:
        # Only an explicit origin changes the fingerprint. The default binding
        # (the checkout at cwd) stays compatible with keys recorded before it.
        fingerprint_material = (
            *fingerprint_material, "deliver-from", normalize_project(deliver_from),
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
    if existing is None:
        tombstone = effective_store.tombstone_for_key(key)
        if tombstone is not None:
            raise SnowError(
                "task_deleted",
                f"The task submitted with idempotency key {key!r} was deleted.",
                next_steps=(
                    "Deleting a task is final for its key; submit the work"
                    " again with a new idempotency key.",
                ),
            )
        archived = task_archive.find_archived_by_request(
            effective_store, key, fingerprint
        )
        if archived == "conflict":
            raise SnowError(
                "idempotency_conflict",
                f"The idempotency key {key!r} was already used with a different"
                " request.",
                next_steps=(
                    "Keep one key per logical submission, or reuse the exact"
                    " same input to retrieve the original task.",
                ),
            )
        if isinstance(archived, dict):
            return archived_task_view(effective_store, archived)
    else:
        if existing["fingerprint"] != fingerprint and (
            existing["fingerprint"] not in legacy_fingerprints
        ):
            raise SnowError(
                "idempotency_conflict",
                f"The idempotency key {key!r} was already used with a different"
                " request.",
                next_steps=(
                    "Keep one key per logical submission, or reuse the exact"
                    " same input to retrieve the original task.",
                ),
            )
        return _submit_view(effective_store.get_task(existing["task_id"]), effective_store)
    # Fingerprint only the caller's request. Replays keep the original snapshot.
    candidates = (
        task_defaults(effective_store.base_dir, agent) if effective_selection.is_empty() else ()
    )
    if candidates:
        effective_selection = candidates[0]
    delivery_targets: list[dict[str, Any]] | None = None
    if not is_free_workflow(effective_workflow):
        try:
            delivery_targets = task_delivery.resolve_targets(project_key, deliver_from)
        except SnowError as err:
            if err.code != "project_not_git":
                raise
            delivery_targets = None
    task = effective_store.create_task(
        project_key=project_key,
        agent=agent,
        workflow=effective_workflow,
        input_path="",  # filled below once the task id exists
        input_sha256=input_sha,
        idempotency_key=key,
        fingerprint=fingerprint,
        source_path=source_path,
        title=effective_title,
    )
    task_dir = effective_store.create_task_layout(task["task_id"])
    input_path = task_dir / "input.md"
    try:
        fd = os.open(input_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
        write_selection(task_dir, effective_selection, candidates[1:])
    except OSError as write_err:
        effective_store.update_task(task["task_id"], state="cancelled")
        effective_store.delete_request(key)  # same key must be able to retry
        raise SnowError(
            "task_input_write_failed",
            f"The task input snapshot could not be written under {str(task_dir)!r}.",
            next_steps=("Check permissions of the snow-agent config directory.",),
        ) from write_err
    if delivery_targets:
        effective_store.replace_delivery_targets(task["task_id"], delivery_targets)
    effective_store.update_task(task["task_id"], input_path=str(input_path))
    task["input_path"] = str(input_path)
    return _submit_view(task, effective_store)


# ---- queue views --------------------------------------------------------------




def record_execution_failure(
    store: TaskStore,
    task_id: str,
    reason: str,
    detail: dict[str, Any] | None,
) -> dict[str, Any]:
    """Converge one failed execution: bounded retry with backoff, else failed."""
    detail = dict(detail or {})
    if reason in NON_RETRYABLE_REASONS:
        current = store.find_task(task_id)
        if current is None:
            return {"action": "failed", "reason": reason, "non_retryable": True}
        stage = current["stage"]
        if not store.set_failed(task_id, reason, detail):
            return {"action": "noop"}
        store.add_step(
            task_id, stage, "attempt_failed",
            {"reason": reason, "action": "failed", "non_retryable": True},
        )
        return {"action": "failed", "reason": reason, "non_retryable": True}
    verdict = store.record_attempt_failure(
        task_id,
        reason,
        detail,
        max_attempts=MAX_TASK_ATTEMPTS,
        retry_delays=RETRY_DELAYS_S,
    )
    current = store.find_task(task_id)
    if current is None:
        return verdict  # deleted while converging; no orphan step rows
    stage = current["stage"]
    store.add_step(
        task_id,
        stage,
        "attempt_failed",
        {
            "reason": reason,
            "action": verdict["action"],
            "attempt_count": verdict.get("attempt_count"),
            "not_before": verdict.get("not_before"),
        },
    )
    return verdict


# ---- resume ------------------------------------------------------------------------


def resume_task(
    task_id: str,
    *,
    store: TaskStore | None = None,
    deliver_from: str | None = None,
) -> dict[str, Any]:
    """Verify a paused or failed task and requeue it at the queue tail.

    Resume first verifies recorded facts (processes stopped, reports, git
    baselines); only then does it atomically clear the old blocker, open a new
    retry cycle and queue the task behind everything currently waiting. A
    verification failure keeps the task exactly as it was.
    """
    effective_store = store or TaskStore()
    effective_store.init()
    task = effective_store.find_task(task_id)
    if task is None:
        manifest = task_archive.find_archived(effective_store, task_id)
        if manifest is not None:
            raise SnowError(
                "invalid_task_state",
                f"Task {task_id} is archived as {manifest.get('state')};"
                " archived terminal tasks are never resumed.",
                next_steps=("Submit a new task to redo the work.",),
            )
        raise SnowError(
            "task_not_found",
            f"Task {task_id!r} does not exist.",
            next_steps=("Run 'snow-agent task list' to see known tasks.",),
        )
    if task["state"] in ("queued", "running"):
        raise SnowError(
            "invalid_task_state",
            f"Task {task_id} is {task['state']}; resume applies to failed, paused,"
            " blocked or unknown tasks.",
            next_steps=(f"Poll 'snow-agent task show {task_id}' instead.",),
        )
    if task["state"] in TERMINAL_STATES:
        raise SnowError(
            "invalid_task_state",
            f"Task {task_id} is {task['state']}; terminal tasks are never restarted.",
            next_steps=("Submit a new task to redo the work.",),
        )
    if deliver_from:
        task_delivery.bind_existing(effective_store, task, deliver_from)
        task = effective_store.get_task(task_id)
    elif (
        not is_free_workflow(task.get("workflow"))
        and task.get("blocked_reason") == "delivery_target_required"
        and not effective_store.delivery_targets(task_id)
    ):
        raise SnowError(
            "delivery_target_required",
            f"Task {task_id} has no verified delivery branch.",
            next_steps=(
                "Resume with --deliver-from PATH, where PATH is the workspace"
                " checked out on the branch that should receive the commits.",
                f"snow-agent task resume {task_id} --deliver-from PATH",
            ),
        )
    if pending_stop_action(task) is not None:
        raise SnowError(
            "resume_not_ready",
            f"Task {task_id} has a pending {pending_stop_action(task)} request;"
            " finish or retry that command before resuming.",
            next_steps=(
                "Retry the pending stop command (it converges), or wait for the"
                " running worker to finish it.",
            ),
        )
    verdict = verify_task(task, store=effective_store)
    if verdict["action"] != "requeue":
        raise SnowError(
            "resume_not_ready",
            f"Verification cannot continue task {task_id}: {verdict.get('reason')}.",
            next_steps=verdict.get("next_steps") or (),
            details=verdict.get("detail"),
        )
    _check_resume_baseline(effective_store, task)
    effective_store.requeue_task(
        task_id, stage=verdict.get("stage", task["stage"]), tail=True
    )
    resumed = effective_store.get_task(task_id)
    return {
        "task_id": task_id,
        "state": "queued",
        "stage": verdict.get("stage", task["stage"]),
        "verification": verdict,
        "delivery": task_delivery.public_targets(effective_store, resumed),
    }


def _check_resume_baseline(store: TaskStore, task: dict[str, Any]) -> None:
    """Refuse resume when a frozen repository left the task's baseline line."""
    if is_free_workflow(task.get("workflow")):
        return
    for repo in store.repos_for(task["task_id"]):
        repo_path = Path(repo["repo_path"])
        try:
            head = task_git.run_git(repo_path, "rev-parse", "HEAD").strip()
        except SnowError:
            continue  # reported by the worker when it actually runs
        if not task_git.is_ancestor(repo_path, repo["baseline_head"], head):
            raise SnowError(
                "resume_not_ready",
                f"Repository {repo['repo_path']} moved off the baseline frozen"
                f" for this task ({repo['baseline_head'][:12]} -> {head[:12]}).",
                next_steps=(
                    "Restore the expected branch state, or delete this task and"
                    " submit a new one against the current baseline.",
                ),
                details={"repo": repo["repo_path"], "head": head},
            )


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


def _missing_report_budget_left(store: TaskStore, task_id: str, stage: str) -> bool:
    return store.consecutive_missing_reports(task_id, stage) < MAX_MISSING_REPORTS


def _attempt_budget_left(task: dict[str, Any]) -> bool:
    """Whether the current recovery cycle may still execute once more."""
    return int(task.get("attempt_count") or 0) < MAX_TASK_ATTEMPTS


def implementation_invalidated(store: TaskStore, task_id: str) -> bool:
    """Require fresh acceptance after rollback or replay onto a newer HEAD."""
    recheck = store.latest_step(task_id, "recheck_implementation")
    if recheck:
        accepted = store.latest_step(task_id, "implementation_accepted")
        if not accepted or accepted["id"] < recheck["id"]:
            return True
    report = store.latest_report(task_id, "implemented")
    if report is None:
        return False
    marker = store.latest_step(task_id, kind="pause_rollback_invalidated")
    return (
        marker is not None
        and marker["detail"].get("evidence_sha256") == report["evidence_sha256"]
    )


def _implementation_ready(store: TaskStore, task_id: str) -> bool:
    return task_ipc.implementation_ready(store, task_id) and not implementation_invalidated(
        store, task_id
    )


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

    if pending_stop_action(task) is not None:
        return {
            "action": "requeue",
            "stage": "finalize" if stage == "commit" else stage,
            "reason": "stop request finish: verify processes stopped, roll back"
            " the task's changes, then close the task",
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
    ``blocked`` (needs human verification first) or ``failed`` (the bounded
    retry budget is spent; the task waits in history for a user resume).
    """
    effective_store = store or TaskStore()
    if is_free_workflow(task.get("workflow")):
        return _verify_free_task(task, store=effective_store)
    task_id = task["task_id"]
    stage = task["stage"]
    if stage == "validate":
        stage = (
            "commit" if _implementation_ready(effective_store, task_id) else "implement"
        )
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
            if _implementation_ready(effective_store, task_id):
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
            if not _attempt_budget_left(task):
                return {
                    "action": "failed",
                    "reason": "retry_budget_exhausted",
                    "detail": {
                        "stage": "implement",
                        "session": task.get("session_id"),
                    },
                    "next_steps": (
                        "Fix the reported error, then run 'snow-agent task resume"
                        f" {task_id}' to open a new recovery cycle.",
                    ),
                }
            if task.get("session_id"):
                return {
                    "action": "requeue",
                    "stage": "implement",
                    "reason": "agent stopped without a stage report; resume the same"
                    " session for a missing-report round",
                }
            return {
                "action": "requeue",
                "stage": "implement",
                "reason": "agent stopped without a report or session; open a new"
                " session from the immutable plan",
            }
        if stage == "commit":
            if effective_store.latest_report(task_id, "committed") is not None:
                return {
                    "action": "requeue",
                    "stage": "finalize",
                    "reason": "commit report is persisted; continue with finalization",
                }
            recovered = task_git.recover_commit_intents(effective_store, task_id)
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
            if not _attempt_budget_left(task):
                return {
                    "action": "failed",
                    "reason": "retry_budget_exhausted",
                    "detail": {"stage": "commit", "session": task.get("session_id")},
                    "next_steps": (
                        "Fix the reported error, then run 'snow-agent task resume"
                        f" {task_id}' to open a new recovery cycle.",
                    ),
                }
            if task.get("session_id"):
                return {
                    "action": "requeue",
                    "stage": "commit",
                    "reason": "agent stopped without the committed report; resume"
                    " the same session for a missing-report round",
                }
            return {
                "action": "requeue",
                "stage": "commit",
                "reason": "open a new session that only reports the remaining"
                " commit messages",
            }
        if stage == "finalize":
            return {"action": "requeue", "stage": "finalize", "reason": "finalize is Snow-side"}

    # paused / failed / blocked / unknown: resume-side verification
    if (
        stage == "preflight"
        and task.get("blocked_reason") == "worktree_not_clean"
        and pending_stop_action(task) is None
    ):
        return _recover_worktree_not_clean(task)
    if pending_stop_action(task) is not None:
        return {
            "action": "requeue",
            "stage": stage,
            "reason": "stop request finish: verify writes stopped, roll back the"
            " task's changes, then close the task as requested",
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
        if _implementation_ready(effective_store, task_id):
            return {"action": "requeue", "stage": "commit", "reason": "report persisted"}
        if task.get("session_id"):
            return {
                "action": "requeue",
                "stage": "implement",
                "reason": "resume the same session and request the missing report",
            }
        return {
            "action": "requeue",
            "stage": "implement",
            "reason": "no valid report and no session; open a new session from"
            " the immutable plan and the verified execution facts",
        }
    if stage == "commit":
        if effective_store.latest_report(task_id, "committed") is not None:
            return {"action": "requeue", "stage": "finalize", "reason": "report persisted"}
        recovered = task_git.recover_commit_intents(effective_store, task_id)
        if recovered:
            for record in recovered:
                effective_store.add_step(task_id, "commit", "commit_done", record)
            return {"action": "requeue", "stage": "finalize", "detail": {"recovered": recovered}}
        if task.get("session_id"):
            return {"action": "requeue", "stage": "commit", "reason": "resume the commit round"}
        return {
            "action": "requeue",
            "stage": "commit",
            "reason": "open a new session that only reports the remaining"
            " commit messages",
        }
    return {"action": "blocked", "reason": f"unverifiable stage {stage!r}"}


# ---- targets ------------------------------------------------------------------


def targets(*, store: TaskStore | None = None) -> list[dict[str, Any]]:
    """Probe every delivered adapter on this device."""
    _ = store  # probes are device-level; the store is not consulted
    results = []
    probes = {}
    for agent, module in agent_adapters.adapter_registry().items():
        if module not in probes:
            probes[module] = agent_adapters.probe_target(agent).to_dict()
        results.append({**probes[module], "agent": agent})
    return results


def model_catalog(agent: str) -> dict[str, Any]:
    """The device's provider/model/reasoning catalog for one target."""
    return agent_adapters.catalog_for(agent)


# ---- misc helpers used by the worker ------------------------------------------


def task_completed(store: TaskStore, task_id: str) -> bool:
    """True once the task has been marked completed.

    A local ``task report --stage done`` sets this while the worker may still
    be observing the agent. The worker must not overwrite that state.
    """
    row = store.find_task(task_id)
    return row is not None and row["state"] == "completed"


def cli_invocation() -> list[str]:
    """CLI entry referenced inside agent prompts and generated scripts."""
    return task_contract.cli_invocation()


def dev_checkout() -> bool:
    """True when this process runs the source tree via an editable install."""
    return task_contract.dev_checkout()
