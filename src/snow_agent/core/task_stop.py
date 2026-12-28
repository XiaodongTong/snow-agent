"""Task stop requests, process verification and rollback."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from . import agent_adapters, task_archive, task_checkpoint, task_delivery, task_git, task_locks
from . import platform_proc as pp
from .errors import SnowError
from .task_policy import is_free_workflow
from .task_store import FAILURE_STATES, TERMINAL_STATES, TaskStore
from .util import group_alive, process_alive

STOP_VERIFY_TIMEOUT_S = 30.0


def pending_stop_action(task: dict[str, Any]) -> str | None:
    """The pending pause/cancel/delete request, including legacy cancel flags."""
    action = task.get("stop_request")
    if action in ("pause", "cancel", "delete"):
        return action
    if task.get("cancel_requested"):
        return "cancel"
    return None


def stop_task_agents(
    store: TaskStore, task: dict[str, Any], *, settle: bool = False
) -> None:
    """Stop every agent process group this task ever started.

    The task's native session is also interrupted once the groups are gone —
    for targets whose turn can outlive the client process — when ``settle`` is
    asked for, when this call signalled a group, or while Snow still schedules
    the task (running or queued: a hard-killed client leaves no group to
    signal). A paused or blocked task with nothing running is left alone: its
    session may have been taken over interactively.
    """
    stop_sequence = agent_adapters.stop_sequence(task["agent"])
    stopped = settle or task.get("state") in ("running", "queued")
    for stage in ("preflight", "implement", "commit"):
        attempt = store.active_attempt(task["task_id"], stage)
        pgid = attempt.get("agent_pid") if attempt else None
        if not pgid:
            continue
        if pp.WINDOWS:
            started_at = attempt.get("agent_started_at")
            if started_at and process_alive(pgid, started_at):
                pp.stop_verified_tree(pgid, started_at)
                stopped = True
            continue
        if not (process_alive(pgid, attempt.get("agent_started_at")) or group_alive(int(pgid))):
            continue
        stopped = True
        for sig, wait_s in stop_sequence:
            try:
                os.killpg(int(pgid), sig)
            except (ProcessLookupError, PermissionError, TypeError):
                break
            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline:
                if not group_alive(int(pgid)):
                    break
                time.sleep(0.2)
            if not group_alive(int(pgid)):
                break
    if stopped:
        agent_adapters.settle_session(task["agent"], task.get("session_id"))


def agent_groups_stopped(
    store: TaskStore, task: dict[str, Any], *, extra_pgids: tuple[int, ...] = ()
) -> bool:
    """True once no agent process group of this task is alive."""
    for stage in ("preflight", "implement", "commit"):
        attempt = store.active_attempt(task["task_id"], stage)
        pgid = attempt.get("agent_pid") if attempt else None
        if pgid and (process_alive(pgid, attempt.get("agent_started_at"))
                     if pp.WINDOWS else group_alive(int(pgid))):
            return False
    blocked_pgid = _blocked_pgid(task)
    if blocked_pgid is not None and group_alive(blocked_pgid):
        return False
    return all(not group_alive(pgid) for pgid in extra_pgids)


def wait_groups_stopped(
    store: TaskStore,
    task: dict[str, Any],
    *,
    timeout_s: float = STOP_VERIFY_TIMEOUT_S,
    extra_pgids: tuple[int, ...] = (),
) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if agent_groups_stopped(store, store.get_task(task["task_id"]), extra_pgids=extra_pgids):
            return True
        time.sleep(0.5)
    return agent_groups_stopped(store, store.get_task(task["task_id"]), extra_pgids=extra_pgids)


def rollback_task_changes(store: TaskStore, task: dict[str, Any]) -> list[dict[str, Any]]:
    """Roll back this task's uncommitted changes; keep foreign edits and commits.

    Attribution is verifiable exactly when the frozen baseline is clean: the
    repo locks guarantee no other Snow task wrote meanwhile, so every
    uncommitted change after the frozen baseline belongs to this task. Before
    the baseline is frozen (preflight), or once HEAD left the baseline line,
    changes cannot be attributed and the caller must keep the stop unfinished.
    """
    records: list[dict[str, Any]] = []
    if is_free_workflow(task.get("workflow")):
        return records  # free delegation has no frozen write scope to verify
    task_id = task["task_id"]
    # A task outside the queue no longer owns today's checkout. Cancelling
    # it later must never clean files written by a subsequent task or user.
    if task["state"] in (*FAILURE_STATES, "paused") or task_checkpoint.pending(store, task_id):
        return records
    frozen = store.repos_for(task_id)
    if not frozen:
        # Coding tasks before the freeze: a dirty project mixes the user's own
        # pending changes with anything a preflight round started.
        if store.attempts_for(task_id) and task["stage"] == "preflight":
            try:
                dirty = task_git.dirty_worktrees(Path(task["project_key"]))
            except SnowError:
                dirty = [{"repo": task["project_key"]}]
            if dirty:
                raise SnowError(
                    "stop_rollback_unsafe",
                    "The task stopped during preflight with uncommitted changes"
                    " that Snow cannot attribute to it (the rollback baseline"
                    " was not frozen yet).",
                    next_steps=(
                        "Commit or stash the listed changes yourself, then run"
                        " the same command again to finish the stop.",
                    ),
                    details={"repos": dirty},
                )
        return records
    for repo in frozen:
        repo_path = Path(repo["repo_path"])
        status = task_git.uncommitted_status(repo_path)
        if not status:
            continue
        head = task_git.run_git(repo_path, "rev-parse", "HEAD").strip()
        if not task_git.is_ancestor(repo_path, repo["baseline_head"], head):
            raise SnowError(
                "stop_rollback_unsafe",
                f"HEAD of {repo['repo_path']} no longer contains the baseline"
                f" {repo['baseline_head'][:12]} frozen for this task, so its"
                " uncommitted changes cannot be attributed.",
                next_steps=(
                    "Inspect the repository yourself, then run the same command"
                    " again once the workspace is consistent.",
                ),
                details={"repo": repo["repo_path"], "head": head},
            )
        task_git.run_git(repo_path, "reset", "--hard", head)
        task_git.run_git(repo_path, "clean", "-fd")
        records.append(
            {
                "repo": repo["repo_path"],
                "restored_to": head,
                "status_before": status.strip()[-2000:],
            }
        )
    return records


def complete_stop(
    store: TaskStore, task_id: str, action: str, *, extra_pgids: tuple[int, ...] = ()
) -> dict[str, Any]:
    """Finish one stop request after its processes are confirmed stopped.

    Rolls back the task's own uncommitted changes, then applies the requested
    end state. A rollback that cannot be attributed leaves the task blocked
    with the stop request still pending, so a retry converges.
    """
    task = store.get_task(task_id)
    store.cleanup_socket(task_id)
    refusal = task_delivery.stop_refusal(store, task)
    if refusal is not None:
        store.clear_stop(task_id)
        store.set_blocked(task_id, "delivery_incomplete", refusal)
        store.add_step(task_id, task["stage"], "delivery_stop_kept", refusal)
        return {
            "task_id": task_id,
            "state": "blocked",
            "delivery_kept": True,
            "note": refusal["message"],
        }
    try:
        rollback = rollback_task_changes(store, task)
    except SnowError:
        raise
    if rollback:
        store.add_step(
            task_id,
            task["stage"],
            "stop_rollback",
            {"action": action, "repos": rollback},
        )
        if action == "pause":
            # The rollback destroyed the work the accepted implementation
            # report describes; a later resume must re-run the implementation
            # instead of committing a snapshot that no longer exists.
            report = store.latest_report(task_id, "implemented")
            if report is not None:
                store.add_step(
                    task_id,
                    task["stage"],
                    "pause_rollback_invalidated",
                    {"evidence_sha256": report["evidence_sha256"]},
                )
    previous_state = task["state"]
    if action == "pause":
        store.set_paused(task_id, "paused_by_user", {"stage": task["stage"]})
        store.add_step(task_id, task["stage"], "pause_recorded", {"previous_state": previous_state})
        return {"task_id": task_id, "state": "paused", "paused_now": True}
    if action == "cancel":
        store.mark_terminal(task_id, "cancelled")
        store.add_step(
            task_id,
            task["stage"],
            "cancel_verified",
            {"dirty_repos": [], "previous_state": previous_state},
        )
        task_archive.maintain_retention(store)
        return {
            "task_id": task_id,
            "state": "cancelled",
            "cancelled_now": True,
            "previous_state": previous_state,
        }
    store.remove_task_rows(task_id, tombstone_request=True)
    store.remove_task_dir(task_id)
    task_archive.delete_archived(store, task_id)
    return {"task_id": task_id, "deleted": True, "previous_state": previous_state}


def _task_lock_keys(store: TaskStore, task: dict[str, Any]) -> tuple[list[str], list[str]]:
    """(project key, repo lock keys) for the stop path."""
    if is_free_workflow(task.get("workflow")):
        return [task["project_key"]], []
    if task["stage"] == "preflight":
        try:
            repos = task_git.discover_repos(Path(task["project_key"]))
        except SnowError:
            repos = []
        return [task["project_key"]], [repo.common_dir for repo in repos]
    return [task["project_key"]], [repo["common_dir"] for repo in store.repos_for(task["task_id"])]


def execute_stop(store: TaskStore, task_id: str, action: str) -> dict[str, Any]:
    """Run the stop flow now, on the execution side, without a live worker.

    Takes the same project/repository locks a worker would hold; if a live
    worker owns them the request is only persisted and the worker finishes it.
    """
    task = store.get_task(task_id)
    if task["state"] == "running" and process_alive(
        task.get("worker_pid"), task.get("worker_started_at")
    ):
        store.request_stop(task_id, action)
        return {
            "task_id": task_id,
            "state": "running",
            "accepted": True,
            "note": (
                "Stop request recorded; the running worker stops the agent,"
                " rolls back this task's uncommitted changes and finishes the"
                f" {action}."
            ),
        }
    if task["state"] in ("queued", "paused") and not store.attempts_for(task_id):
        # Nothing ever ran: no processes to stop, no changes to attribute.
        if action == "delete":
            store.remove_task_rows(task_id, tombstone_request=True)
            store.remove_task_dir(task_id)
            task_archive.delete_archived(store, task_id)
            return {"task_id": task_id, "deleted": True, "previous_state": task["state"]}
        if store.transition_queued_task(task_id, "paused" if action == "pause" else "cancelled"):
            if action == "pause":
                store.add_step(
                    task_id,
                    task["stage"],
                    "pause_recorded",
                    {"previous_state": task["state"]},
                )
                return {"task_id": task_id, "state": "paused", "paused_now": True}
            store.add_step(
                task_id,
                task["stage"],
                "cancel_verified",
                {"dirty_repos": [], "previous_state": task["state"]},
            )
            task_archive.maintain_retention(store)
            return {
                "task_id": task_id,
                "state": "cancelled",
                "cancelled_now": True,
                "previous_state": task["state"],
            }
        task = store.get_task(task_id)  # claimed meanwhile; fall through
    proj_keys, repo_keys = _task_lock_keys(store, task)
    holder = task_locks.holder_for(store.base_dir, task_id)
    fds: list[int] = []
    try:
        for kind, keys in (("proj", proj_keys), ("repo", repo_keys)):
            for key in keys:
                taken, contention = task_locks.acquire_lock(
                    kind, key, holder, legacy_dir=store.locks_dir
                )
                if contention is not None:
                    # Another process owns a lock and will observe the request:
                    # this task's live worker, or a task of another config
                    # directory that still holds the workspace.
                    store.request_stop(task_id, action)
                    if task_locks.holder_is_foreign(contention["holder"], store.base_dir):
                        note = (
                            "Stop request recorded; the workspace is currently held by"
                            f" {task_locks.holder_summary(contention['holder'])}."
                            f" The {action} completes once that task releases the"
                            " workspace."
                        )
                    else:
                        note = (
                            f"Stop request recorded; the task's worker finishes the {action}."
                        )
                    return {
                        "task_id": task_id,
                        "state": store.get_task(task_id)["state"],
                        "accepted": True,
                        "note": note,
                    }
                fds.extend(taken)
        stop_task_agents(store, store.get_task(task_id))
        if not wait_groups_stopped(store, store.get_task(task_id)):
            store.set_blocked(
                task_id,
                "stop_verify_failed",
                {"message": "The agent process group could not be confirmed stopped."},
            )
            raise SnowError(
                "stop_verify_failed",
                "The task's agent processes could not be confirmed stopped.",
                next_steps=(
                    "Stop the remaining processes yourself, then run the same command again.",
                ),
            )
        return complete_stop(store, task_id, action)
    finally:
        task_locks.release_fds(fds)


def pause_task(task_id: str, *, store: TaskStore | None = None) -> dict[str, Any]:
    """Pause a task: stop it, roll back its own changes, release the queue."""
    effective_store = store or TaskStore()
    effective_store.init()
    task = effective_store.get_task(task_id)
    if task["state"] in TERMINAL_STATES:
        raise SnowError(
            "invalid_task_state",
            f"Task {task_id} is already {task['state']}; pause applies to"
            " queued, running, paused, failed, blocked or unknown tasks.",
            next_steps=(f"Run 'snow-agent task show {task_id}' for its final result.",),
        )
    if task["state"] == "paused":
        return {"task_id": task_id, "state": "paused", "paused_now": False}
    result = execute_stop(effective_store, task_id, "pause")
    if result.get("accepted"):
        return result
    return result


def cancel_task(task_id: str, *, store: TaskStore | None = None) -> dict[str, Any]:
    """Cancel a task; completed tasks are cancelled, cancelled stays put."""
    effective_store = store or TaskStore()
    effective_store.init()
    task = effective_store.find_task(task_id)
    if task is None:
        manifest = task_archive.find_archived(effective_store, task_id)
        if manifest is not None:
            updated = task_archive.cancel_archived(effective_store, task_id)
            return {
                "task_id": task_id,
                "state": updated["state"],
                "cancelled_now": updated["state"] == "cancelled"
                and manifest["state"] != "cancelled",
                "archived": True,
            }
        raise SnowError(
            "task_not_found",
            f"Task {task_id!r} does not exist.",
            next_steps=("Run 'snow-agent task list' to see known tasks.",),
        )
    if task["state"] == "cancelled":
        return {"task_id": task_id, "state": "cancelled", "cancelled_now": False}
    if task["state"] == "completed":
        # Accept the cancellation of a finished task; keep its results and the
        # original terminal time (a repeated cancel never refreshes history).
        effective_store.mark_terminal(task_id, "cancelled")
        effective_store.add_step(
            task_id,
            task["stage"],
            "cancel_verified",
            {"dirty_repos": [], "previous_state": "completed"},
        )
        task_archive.maintain_retention(effective_store)
        return {
            "task_id": task_id,
            "state": "cancelled",
            "cancelled_now": True,
            "previous_state": "completed",
        }
    result = execute_stop(effective_store, task_id, "cancel")
    return result


def delete_task(task_id: str, *, store: TaskStore | None = None) -> dict[str, Any]:
    """Delete a task in any state, or its archive; idempotent."""
    effective_store = store or TaskStore()
    effective_store.init()
    task = effective_store.find_task(task_id)
    if task is None:
        deleted_archive = task_archive.delete_archived(effective_store, task_id)
        return {"task_id": task_id, "deleted": deleted_archive}
    result = execute_stop(effective_store, task_id, "delete")
    return result


# ---- retry budget -----------------------------------------------------------------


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
