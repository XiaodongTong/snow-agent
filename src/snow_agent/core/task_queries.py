"""Read-only task queries, live/archive projections and cursor pagination."""

from __future__ import annotations

import base64
import binascii
import json
from pathlib import Path
from typing import Any

from . import (
    agent_adapters,
    task_addenda,
    task_archive,
    task_checkpoint,
    task_contract,
    task_delivery,
    task_locks,
)
from .delegation_targets import GROK_BUILD_NAMES
from .errors import SnowError
from .model_selection import read_selection
from .task_policy import MAX_TASK_ATTEMPTS, is_free_workflow, normalize_project, normalize_workflow
from .task_socket import PATH_REMEDY
from .task_store import FAILURE_STATES, TERMINAL_STATES, TaskStore, device_id

LIST_VIEW_TYPES = ("queue", "history", "failed")

# String fields task show already copies out of zcode-model.json.
_ZCODE_SELECTION_KEYS = (
    "source_provider",
    "provider",
    "model",
    "reasoning",
    "start_status",
)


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
    " check the worktree or create a git commit. A chat reply does not finish"
    " it. From any local shell, 'snow-agent task report TASK_ID --stage done"
    " --summary \"...\"' marks it completed; SNOW_TASK_SOCKET is not required."
)


def queue_position(store: TaskStore, task: dict[str, Any]) -> int | None:
    """0 while running; otherwise the position among tasks that share a delivery branch."""
    ordered = store.queue_peers(task)
    ids = [item["task_id"] for item in ordered]
    if task["task_id"] not in ids:
        return None
    return ids.index(task["task_id"])


def blocking_task(store: TaskStore, task: dict[str, Any]) -> str | None:
    """The earlier task that holds a shared directory or delivery branch."""
    earlier = [
        item for item in store.queue_peers(task) if item["queue_seq"] < task["queue_seq"]
    ]
    if not earlier:
        return None
    return min(earlier, key=lambda item: item["queue_seq"])["task_id"]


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
        {
            **step["detail"],
            "source": "snow",
            "status": "passed" if step["detail"].get("exit_code") == 0 else "failed",
        }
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


def _workspace_occupied_view(
    task: dict[str, Any], own_base_dir: Path
) -> dict[str, Any] | None:
    """The foreign holder this queued task waits for, verified live.

    A losing worker records which lock it contended on. The holder is
    reported only while that lock is still held by another configuration
    directory, so the view never describes an occupancy that already ended;
    the record itself stays until the next successful claim.
    """
    if (
        task.get("state") != "queued"
        or task.get("blocked_reason") != task_locks.WORKSPACE_OCCUPIED_REASON
    ):
        return None
    try:
        detail = json.loads(task.get("blocked_detail") or "")
    except (TypeError, ValueError):
        return None
    if not isinstance(detail, dict) or not detail.get("lock_path"):
        return None
    lock_path = Path(detail["lock_path"])
    return task_locks.foreign_occupancy(
        lock_path, detail.get("workspace"), task_locks.probe_holder(lock_path), own_base_dir
    )


def _error_view(task: dict[str, Any]) -> dict[str, Any] | None:
    if not task.get("blocked_reason"):
        return None
    if task["blocked_reason"] == task_locks.WORKSPACE_OCCUPIED_REASON:
        return None  # a queued task's wait note, reported in workspace_occupied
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


def workspace_occupied_hint(occupied: dict[str, Any]) -> str:
    """The readable wait explanation for a workspace held by another config dir."""
    holder = occupied.get("holder") or {}
    return (
        "The workspace is held by another snow-agent configuration"
        f" directory: {holder.get('config_dir')}"
        f" (daemon pid {holder.get('daemon_pid')},"
        f" task {holder.get('task_id')}). This task starts when that task"
        " releases the workspace; no action is needed."
        " 'snow-agent daemon status' lists the occupied workspaces."
    )


def _next_steps(
    task: dict[str, Any], blocked_by: str | None, occupied: dict[str, Any] | None
) -> list[str]:
    steps: list[str] = []
    if task["state"] == "queued" and occupied:
        steps.append(workspace_occupied_hint(occupied))
    elif task["state"] == "queued" and blocked_by:
        steps.append(
            f"This project's queue is held by task {blocked_by};"
            " check it with 'snow-agent task show"
            f" {blocked_by}'."
        )
    elif task["state"] == "queued" and task.get("not_before"):
        steps.append(
            f"The previous execution failed; Snow retries automatically at"
            f" {task['not_before']} (attempt"
            f" {int(task.get('attempt_count') or 0) + 1} of {MAX_TASK_ATTEMPTS})."
            " Poll this task again later."
        )
    elif task["state"] == "queued":
        steps.append("The task is waiting for a worker; poll it again later.")
    elif task["state"] in ("paused", "failed"):
        reason = task.get("blocked_reason")
        if reason == "ipc_socket_path_too_long":
            steps.append(PATH_REMEDY)
            steps.append(f"Run 'snow-agent task resume {task['task_id']}' using that path.")
        elif reason == "workspace_trust_required":
            agent = task.get("agent")
            if agent in GROK_BUILD_NAMES:
                steps.append(
                    "On the execution device, open Grok Build (grok) or Cursor Agent"
                    f" (cursor-agent) in {task['project_key']} and confirm directory trust."
                    f" Then run 'snow-agent task resume {task['task_id']}'."
                )
            elif agent == "codex":
                steps.append(
                    "On the execution device, check the project's trust_level in"
                    " ~/.codex/config.toml or open Codex (codex) in"
                    f" {task['project_key']} and confirm directory trust."
                    f" Then run 'snow-agent task resume {task['task_id']}'."
                )
            else:
                label = agent or "the agent"
                steps.append(
                    f"On the execution device, open {label} in {task['project_key']}"
                    " and confirm directory trust."
                    f" Then run 'snow-agent task resume {task['task_id']}'."
                )
        elif reason == "worktree_not_clean":
            steps.append(
                "Commit or stash the pending changes in every affected repository,"
                f" then run 'snow-agent task resume {task['task_id']}'."
            )
        elif reason == "restore_conflict":
            steps.append(
                "Check the saved patches against the current branch. Resolve conflicting"
                f" changes before retrying 'snow-agent task resume {task['task_id']}'."
            )
        elif reason == "credential_expired":
            steps.append(
                "The agent credential expired repeatedly immediately after"
                " refresh; automatic recovery stopped to avoid looping."
                " Verify the ZCode Desktop login, Coding Plan entitlement,"
                " and device clock, then run"
                f" 'snow-agent task resume {task['task_id']}' to continue."
            )
        elif reason == "retry_budget_exhausted" or int(task.get("attempt_count") or 0) >= (
            MAX_TASK_ATTEMPTS
        ):
            steps.append(
                f"The task stopped after {MAX_TASK_ATTEMPTS} failed executions;"
                f" fix the reported error (error code {reason}) and run"
                f" 'snow-agent task resume {task['task_id']}' to try again."
            )
        else:
            steps.append(
                f"The task is {task['state']} and holds no queue slot. Run"
                f" 'snow-agent task resume {task['task_id']}' to continue from"
                " the verified stage."
            )
    elif task["state"] == "blocked" and str(task.get("blocked_reason") or "").startswith(
        "delivery_"
    ):
        reason = task.get("blocked_reason")
        if reason == "delivery_target_required":
            steps.append(
                "Name the workspace that is checked out on the branch which"
                " should receive the commits:"
                f" 'snow-agent task resume {task['task_id']} --deliver-from PATH'."
                " A branch name is not accepted."
            )
        else:
            steps.append(
                "The delivery branch was not moved. Verified commits remain on"
                " the execution checkout. Fix the reported blocker, then resume;"
                f" 'snow-agent task show {task['task_id']}' lists the branch and"
                " any commit that already landed."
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
        # First execution start (queued submit time is not the start) and the
        # terminal time; full UTC timestamps, null when not yet reached.
        "started_at": task.get("started_at"),
        "terminal_at": task.get("terminal_at"),
        "title": task.get("title"),
        "source_path": task.get("source_path"),
    }
    effective_store = store or TaskStore()
    view.update(
        model_selection_fields(
            effective_store.task_dir(task["task_id"]), task.get("agent")
        )
    )
    occupied = _workspace_occupied_view(task, effective_store.base_dir)
    if occupied:
        view["workspace_occupied"] = occupied
    if not include_summary:
        if task["state"] in FAILURE_STATES:
            view["error_code"] = task.get("blocked_reason")
        return view
    blocked_by = blocking_task(effective_store, task)
    view.update(
        {
            "queue_position": queue_position(effective_store, task),
            "blocked_by": blocked_by if task["state"] == "queued" else None,
            "workspace_occupied": occupied,
            "addenda": task_addenda.summary(
                effective_store.steps_for(task["task_id"]),
                effective_store.attempts_for(task["task_id"], "implement"),
            ),
            "retry": _retry_view(task),
            "session": _session_view(effective_store, task),
            "plan_adjustments": _adjustments_view(effective_store, task),
            "validation": _validation_view(effective_store, task["task_id"]),
            "preflight_commits": _preflight_commits_view(effective_store, task["task_id"]),
            "commits": _commits_view(effective_store, task["task_id"]),
            "delivery": task_delivery.public_targets(effective_store, task),
            "error": _error_view(task),
            "next_steps": _next_steps(task, blocked_by, occupied),
        }
    )
    if task["state"] in FAILURE_STATES:
        saved = task_checkpoint.pending(effective_store, task["task_id"])
        if saved:
            directory = effective_store.products_dir(task["task_id"])
            view["saved_changes"] = [str(directory / entry["file"]) for entry in saved["patches"]]
            view["next_steps"].append(f"Saved patches in {directory} are reapplied on resume.")
        if (view.get("error") or {}).get("details", {}).get("checkpoint_error"):
            view["next_steps"].append("Check the workspace. Snow could not safely isolate changes.")
    cred_recovery = _credential_recovery_view(effective_store, task["task_id"])
    if cred_recovery is not None:
        view["credential_recovery"] = cred_recovery
    return view


def model_selection_fields(task_dir: Path, agent: str | None) -> dict[str, Any]:
    """Optional selection fields already stored beside one task.

    The same reads as ``task show``: ``model-selection.json`` for a submitted
    request, and for ZCode the fixed ``zcode-model.json`` written at first
    start. Missing or unreadable files contribute nothing, so a list stays
    usable. Empty results are omitted.
    """
    try:
        return _model_selection_fields(task_dir, agent)
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def _model_selection_fields(task_dir: Path, agent: str | None) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    requested = read_selection(task_dir)
    if not requested.is_empty():
        fields["model_selection_request"] = requested.to_json()
    if agent != "zcode":
        return fields
    try:
        selection = json.loads((task_dir / "zcode-model.json").read_text())
        picked = {
            key: selection[key]
            for key in _ZCODE_SELECTION_KEYS
            if isinstance(selection.get(key), str)
        }
    except (OSError, ValueError, TypeError, AttributeError):
        return fields
    if picked:
        fields["model_selection"] = picked
    return fields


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


def _retry_view(task: dict[str, Any]) -> dict[str, Any]:
    """The bounded-retry state of the current recovery cycle."""
    return {
        "attempts_used": int(task.get("attempt_count") or 0),
        "max_attempts": MAX_TASK_ATTEMPTS,
        "next_attempt_at": task.get("not_before"),
    }


def _credential_recovery_from_rows(
    attempts: list[dict[str, Any]], steps: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """Summarize non-secret credential expiry and recovery counts for diagnostics."""
    recoveries = [s for s in steps if s.get("kind") == "credential_expired_recovery"]
    latest_expires: str | None = None
    for attempt in reversed(attempts):
        value = attempt.get("credential_expires_at")
        if isinstance(value, str) and value:
            latest_expires = value
            break
    if not recoveries and latest_expires is None:
        return None
    return {
        "count": len(recoveries),
        "latest_credential_expires_at": latest_expires,
    }


def _credential_recovery_view(store: TaskStore, task_id: str) -> dict[str, Any] | None:
    return _credential_recovery_from_rows(
        store.attempts_for(task_id),
        store.steps_for(task_id, kind="credential_expired_recovery"),
    )


# ---- pagination ------------------------------------------------------------------


def _encode_cursor(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(token: str) -> dict[str, Any]:
    try:
        padded = token + "=" * (-len(token) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
    except (binascii.Error, ValueError, UnicodeDecodeError, json.JSONDecodeError) as err:
        raise SnowError(
            "invalid_cursor",
            "The --cursor value is not a valid page token from this CLI.",
            next_steps=("Run 'snow-agent task list' without --cursor to start over.",),
        ) from err
    if not isinstance(payload, dict) or payload.get("v") != 1:
        raise SnowError(
            "invalid_cursor",
            "The --cursor value has an unsupported structure or version.",
            next_steps=("Run 'snow-agent task list' without --cursor to start over.",),
        )
    return payload


def _validate_limit(limit: int | None) -> int:
    if limit is None:
        return 10
    if not 1 <= limit <= 20:
        raise SnowError(
            "invalid_option_value",
            f"The --limit value must be 1-20, got {limit!r}.",
            next_steps=("Pick a page size between 1 and 20 tasks.",),
        )
    return limit


def _validate_view(view: str) -> str:
    if view not in LIST_VIEW_TYPES:
        raise SnowError(
            "invalid_option_value",
            f"The --type value must be 'queue', 'failed' or 'history', got {view!r}.",
            next_steps=("Run 'snow-agent task list --help' to see the views.",),
        )
    return view


def list_tasks(
    *,
    cwd: str | None = None,
    limit: int | None = None,
    cursor: str | None = None,
    view: str = "queue",
    store: TaskStore | None = None,
) -> dict[str, Any]:
    """One page of one list view: the live queue, failures or full history.

    queue (default) holds active and explicitly paused tasks in execution order and pages
    by position (its order is live); history includes failures and terminal tasks
    in creation order (seq, newest first), merged across the hot store and
    the archive with keyset pagination.
    """
    effective_store = store or TaskStore()
    effective_store.init()
    page_size = _validate_limit(limit)
    _validate_view(view)
    project_key = normalize_project(cwd) if cwd else None
    filter_label = project_key if cwd else None
    cursor_payload: dict[str, Any] | None = None
    if cursor is not None:
        cursor_payload = _decode_cursor(cursor)
        if cursor_payload.get("type") != view or cursor_payload.get("cwd") != filter_label:
            raise SnowError(
                "invalid_cursor",
                "The --cursor value was issued for a different list type"
                " (--type) or filter (--cwd) than this request.",
                next_steps=(
                    "Keep the same --type/--cwd options across pages, or"
                    " list without --cursor to start over.",
                ),
            )
    if view == "queue":
        offset = 0
        if cursor_payload is not None:
            try:
                offset = int(cursor_payload["offset"])
            except (KeyError, ValueError):
                raise SnowError(
                    "invalid_cursor",
                    "The --cursor value does not carry a queue offset.",
                    next_steps=("Run 'snow-agent task list' without --cursor to start over.",),
                ) from None
            if offset < 0:
                offset = 0
        rows = effective_store.page_queue_tasks(
            project_key=project_key, limit=page_size, offset=offset
        )
        has_more = len(rows) > page_size
        rows = rows[:page_size]
        tasks = [task_view(task, store=effective_store, include_summary=False) for task in rows]
        next_cursor = None
        if has_more:
            next_cursor = _encode_cursor(
                {"v": 1, "type": "queue", "cwd": filter_label, "offset": offset + page_size}
            )
    else:
        top_seq: int | None = None
        last_seq: int | None = None
        if cursor_payload is not None:
            try:
                top_seq = int(cursor_payload["top"])
                last_seq = int(cursor_payload["last"])
            except (KeyError, ValueError):
                raise SnowError(
                    "invalid_cursor",
                    "The --cursor value does not carry history page bounds.",
                    next_steps=("Run 'snow-agent task list' without --cursor to start over.",),
                ) from None
        else:
            # One traversal bound shared by the hot store and the archive, so
            # later pages stay stable while new tasks keep arriving.
            top_seq = max(effective_store.max_seq(), task_archive.max_archived_seq(effective_store))
        hot_rows = effective_store.page_tasks(
            project_key=project_key,
            limit=page_size,
            top_seq=top_seq,
            last_seq=last_seq,
            states=FAILURE_STATES if view == "failed" else TERMINAL_STATES + FAILURE_STATES,
        )
        archived_entries = [] if view == "failed" else task_archive.page_archived(
            effective_store,
            project_key=project_key,
            limit=page_size,
            top_seq=top_seq,
            last_seq=last_seq,
        )
        candidates = sorted(
            [(row["seq"], "hot", row) for row in hot_rows]
            + [(entry["seq"], "archive", entry) for entry in archived_entries],
            key=lambda item: item[0],
            reverse=True,
        )
        tasks: list[dict[str, Any]] = []
        seen: set[str] = set()
        # limit + 1 keeps the has_more lookahead after deduplicating a task
        # that moved from the hot store into the archive between the two reads.
        for _seq, source, payload in candidates:
            if payload["task_id"] in seen:
                continue
            seen.add(payload["task_id"])
            if source == "hot":
                tasks.append(task_view(payload, store=effective_store, include_summary=False))
            else:
                archived_row = {
                    "task_id": payload["task_id"],
                    "seq": payload["seq"],
                    "host": "local",
                    "project": payload.get("project"),
                    "agent": payload.get("agent"),
                    "workflow": normalize_workflow(payload.get("workflow")),
                    "state": payload.get("state"),
                    "stage": payload.get("stage"),
                    "started_at": payload.get("started_at"),
                    "terminal_at": payload.get("terminal_at"),
                    "title": payload.get("title"),
                    "source_path": payload.get("source_path"),
                    "archived": True,
                }
                archived_row.update(
                    model_selection_fields(
                        task_archive.task_archive_dir(effective_store, payload["task_id"]),
                        payload.get("agent"),
                    )
                )
                tasks.append(archived_row)
            if len(tasks) > page_size:
                break
        has_more = len(tasks) > page_size
        tasks = tasks[:page_size]
        next_cursor = None
        if has_more:
            next_cursor = _encode_cursor(
                {
                    "v": 1,
                    "type": view,
                    "top": top_seq,
                    "last": tasks[-1]["seq"],
                    "cwd": filter_label,
                }
            )
    return {
        "tasks": tasks,
        "pagination": {"limit": page_size, "has_more": has_more, "next_cursor": next_cursor},
        "type": view,
    }


# ---- archived views ----------------------------------------------------------------


def _archived_snapshots(directory: Path) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for name in (
        "task", "attempts", "reports", "repos", "delivery_targets", "request",
    ):
        path = directory / f"{name}.json"
        try:
            data[name] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data[name] = None
    return data


def archived_task_view(store: TaskStore, manifest: dict[str, Any]) -> dict[str, Any]:
    """The public view of one archived task (hot-store-free)."""
    directory = task_archive.task_archive_dir(store, manifest["task_id"])
    snapshots = _archived_snapshots(directory)
    steps = task_archive.archived_steps(directory)
    commits = [
        {
            "repo": step["detail"]["repo"],
            "parent": step["detail"]["parent"],
            "head": step["detail"]["head"],
        }
        for step in steps
        if step.get("kind") == "commit_done"
    ] + [
        {"repo": step["detail"]["repo"], "no_change": True}
        for step in steps
        if step.get("kind") == "no_change"
    ]
    task = snapshots.get("task") or {}
    session = None
    if manifest.get("session_id"):
        viewer_cmd, view_hint = agent_adapters.native_viewer(
            manifest.get("agent", ""), manifest["session_id"]
        )
        session = {
            "id": manifest["session_id"],
            "device": device_id(store.base_dir),
            "native_viewer": viewer_cmd,
            "view_hint": view_hint,
        }
    view = {
        "task_id": manifest["task_id"],
        "seq": manifest["seq"],
        "host": "local",
        "project": manifest.get("project"),
        "agent": manifest.get("agent"),
        "workflow": normalize_workflow(manifest.get("workflow")),
        "state": manifest.get("state"),
        "stage": manifest.get("stage"),
        "archived": True,
        "archive_path": str(directory),
        "addenda": task_addenda.summary(steps, snapshots.get("attempts") or []),
        "started_at": manifest.get("started_at"),
        "terminal_at": manifest.get("terminal_at"),
        "title": manifest.get("title"),
        "source_path": manifest.get("source_path"),
        "session": session,
        "preflight_commits": _preflight_commits_from_steps(steps),
        "commits": commits,
        "delivery": task_delivery.public_from_rows(
            snapshots.get("delivery_targets"), steps, task
        ),
        "error": _error_view(task) if task else None,
        "next_steps": (
            ["Archived terminal task; it cannot be resumed."]
            if manifest.get("state") != "cancelled"
            else ["The archived task is cancelled; submit a new task to redo the work."]
        ),
    }
    cred_recovery = _credential_recovery_from_rows(snapshots.get("attempts") or [], steps)
    if cred_recovery is not None:
        view["credential_recovery"] = cred_recovery
    view.update(model_selection_fields(directory, manifest.get("agent")))
    return view


def _preflight_commits_from_steps(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    commits = []
    for step in steps:
        if step.get("kind") != "pending_commit_checked":
            continue
        for record in step.get("detail", {}).get("commits") or []:
            commits.append(
                {"repo": record["repo"], "parent": record["parent"], "head": record["head"]}
            )
    return commits


def show_task(task_id: str, *, store: TaskStore | None = None) -> dict[str, Any]:
    effective_store = store or TaskStore()
    effective_store.init()
    task = effective_store.find_task(task_id)
    if task is not None:
        return task_view(task, store=effective_store)
    manifest = task_archive.find_archived(effective_store, task_id)
    if manifest is not None:
        return archived_task_view(effective_store, manifest)
    raise SnowError(
        "task_not_found",
        f"Task {task_id!r} does not exist on this execution device.",
        next_steps=("Run 'snow-agent task list' (or 'task list --type history').",),
    )


def local_task_detail(*, cwd: str, task_id: str | None = None) -> dict[str, Any]:
    """Inspect one local task, defaulting to the newest submission in the workspace.

    Keep report text local. The standard task view also travels over paired RPC
    and in submit receipts, neither of which needs the implementation summary.
    """
    store = TaskStore()
    if task_id is None:
        store.init()
        project = normalize_project(cwd)
        live = store.page_tasks(project_key=project, limit=1)
        archived = task_archive.page_archived(store, project_key=project, limit=1)
        latest = max(live + archived, key=lambda row: row["seq"], default=None)
        if latest is None:
            raise SnowError("task_not_found", "No tasks in this workspace yet.")
        task_id = latest["task_id"]

    view = show_task(task_id, store=store)
    stage = "done" if is_free_workflow(view["workflow"]) else "implemented"
    if view.get("archived"):
        directory = Path(view["archive_path"])
        try:
            reports = json.loads((directory / "reports.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return view
        if not isinstance(reports, list):
            return view
        report = next(
            (r for r in reversed(reports) if isinstance(r, dict) and r.get("stage") == stage),
            None,
        )
        evidence = directory / "evidence"
    else:
        report = store.latest_report(task_id, stage)
        evidence = store.evidence_dir(task_id)
    if not report or not isinstance(report.get("evidence_path"), str):
        return view
    try:
        data = task_contract.read_evidence_file(evidence / Path(report["evidence_path"]).name)
    except SnowError:
        return view
    if isinstance(data.get("summary"), str):
        view["summary"] = data["summary"]
    if view.get("archived") and data.get("tests_passed") is True:
        view["validation"] = [{"source": "agent", "status": "passed", "summary": data.get("tests")}]
    return view
