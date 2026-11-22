"""Delegation core: submission, queueing, queries, cancel/resume and the
crash-verification decision table.

Business rules live here so the CLI, the daemon and the worker share one
implementation. The project queue key is the execution-side realpath of the
project directory plus this device's persistent identity; FIFO order is the
database sequence, never a client clock.
"""

from __future__ import annotations

import base64
import binascii
import fcntl
import hashlib
import importlib.metadata
import json
import os
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import agent_adapters, task_archive, task_contract, task_git, task_ipc
from .errors import SnowError
from .model_selection import ModelSelection, read_selection, validate_for_agent, write_selection
from .task_store import (
    STAGES,
    TERMINAL_STATES,
    TaskStore,
    device_id,
    sha256_hex,
)
from .util import group_alive, process_alive, process_start_time

WORKFLOW = "coding"
# The two task list views: the live execution queue and the terminal history.
LIST_VIEW_TYPES = ("queue", "history")
FREE_WORKFLOW = "free"
WORKFLOWS = (WORKFLOW, FREE_WORKFLOW)
# Earlier releases named the coding workflow "code-change". Stored task rows
# and callers on older versions (paired devices) still send that value.
LEGACY_WORKFLOW_NAMES = {"code-change": WORKFLOW}
def env_float(name: str, default: float) -> float:
    """Positive float from environment; tests inject shorter waits, production keeps defaults."""
    raw = os.environ.get(name, "").strip()
    if raw:
        try:
            value = float(raw)
        except ValueError:
            return default
        if value > 0:
            return value
    return default


MAX_MISSING_REPORTS = 2
REPORT_GRACE_S = env_float("SNOW_TASK_REPORT_GRACE_S", 10.0)
POLL_INTERVAL_S = 1.0
# One recovery cycle: the first execution plus at most two automatic retries.
MAX_TASK_ATTEMPTS = 3
DEFAULT_RETRY_DELAYS_S = (5.0, 30.0)
STOP_VERIFY_TIMEOUT_S = 30.0
# Credential-expiry auto-recovery convergence bounds (ZCode gateway token expiry).
CREDENTIAL_FAST_FAIL_WINDOW_S = env_float("SNOW_CREDENTIAL_FAST_FAIL_S", 60.0)
CREDENTIAL_RAPID_DELAY_S = env_float("SNOW_CREDENTIAL_RAPID_DELAY_S", 2.0)
MAX_RAPID_CREDENTIAL_FAILURES = 2
# Blocked reasons that mean "verify later", not a failed execution: the daemon
# rechecks them and they never consume the retry budget.
VERIFY_BLOCK_REASONS = frozenset(
    {"agent_processes_alive", "agent_process_alive", "stop_verify_failed"}
)
# Deterministic problems a retry cannot solve: after confirming the processes
# are stopped the task pauses immediately with repair guidance. Unknown codes
# stay inside the bounded budget instead of looping forever.
NON_RETRYABLE_REASONS = frozenset(
    {
        "pending_commit_mismatch",
        "commit_hash_mismatch",
        "commit_precondition_failed",
        "repository_set_changed",
        "baseline_drift",
        "plan_snapshot_mismatch",
        "project_not_git",
        "submodule_unsupported",
        "git_operation_in_progress",
        "invalid_cwd",
        "unknown_stage",
        "report_conflict",
        "invalid_evidence",
        "change_list_mismatch",
        "credential_expired",
    }
)


def _retry_delays_from_env() -> tuple[float, ...]:
    """Backoff seconds between automatic retries; tests inject shorter ones."""
    raw = os.environ.get("SNOW_TASK_RETRY_DELAYS_S", "")
    if raw:
        try:
            values = tuple(float(item) for item in raw.split(",") if item.strip())
        except ValueError:
            return DEFAULT_RETRY_DELAYS_S
        if values:
            return values
    return DEFAULT_RETRY_DELAYS_S


RETRY_DELAYS_S = _retry_delays_from_env()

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


# Task titles are short human-facing labels; strictly below 50 characters.
MAX_TITLE_LENGTH = 49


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
    title: str | None = None,
    workflow: str | None = None,
    idempotency_key: str | None = None,
    selection: ModelSelection | None = None,
    store: TaskStore | None = None,
    request_id: str | None = None,
    source_path: str | None = None,
) -> dict[str, Any]:
    """Persist one queued task and return its public view.

    ``source_path`` is the caller's plan path string from ``--file``, kept
    exactly as typed; inline ``--task`` input leaves it NULL. The internal
    snapshot path (``input_path``) is never exposed as the plan source.
    ``title`` is the caller's short summary; ``None`` keeps the value for
    internal callers and older paired clients, and a present title joins the
    idempotency fingerprint.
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
        return task_view(effective_store.get_task(existing["task_id"]), store=effective_store)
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
    ordered = sorted(active, key=lambda item: item["queue_seq"])
    ids = [item["task_id"] for item in ordered]
    if task["task_id"] not in ids:
        return None
    return ids.index(task["task_id"])


def blocking_task(store: TaskStore, task: dict[str, Any]) -> str | None:
    """The active earlier task that holds this project's execution right."""
    active = store.project_active_tasks(task["project_key"])
    earlier = [item for item in active if item["queue_seq"] < task["queue_seq"]]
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
    elif task["state"] == "queued" and task.get("not_before"):
        steps.append(
            f"The previous execution failed; Snow retries automatically at"
            f" {task['not_before']} (attempt"
            f" {int(task.get('attempt_count') or 0) + 1} of {MAX_TASK_ATTEMPTS})."
            " Poll this task again later."
        )
    elif task["state"] == "queued":
        steps.append("The task is waiting for a worker; poll it again later.")
    elif task["state"] == "paused":
        reason = task.get("blocked_reason")
        if reason == "credential_expired":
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
                "The task is paused and holds no queue slot. Run"
                f" 'snow-agent task resume {task['task_id']}' to continue from"
                " the verified stage."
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
            "retry": _retry_view(task),
            "session": _session_view(effective_store, task),
            "plan_adjustments": _adjustments_view(effective_store, task),
            "validation": _validation_view(effective_store, task["task_id"]),
            "preflight_commits": _preflight_commits_view(effective_store, task["task_id"]),
            "commits": _commits_view(effective_store, task["task_id"]),
            "error": _error_view(task),
            "next_steps": _next_steps(task, blocked_by),
        }
    )
    cred_recovery = _credential_recovery_view(effective_store, task["task_id"])
    if cred_recovery is not None:
        view["credential_recovery"] = cred_recovery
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


def _parse_utc_timestamp(value: str | None) -> float | None:
    if not value or not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def is_rapid_credential_failure(
    *,
    duration_s: float,
    started_wall_s: float,
    ended_wall_s: float,
    credential_expires_at: str | None,
    previous_expires_at: str | None,
    fast_fail_window_s: float = CREDENTIAL_FAST_FAIL_WINDOW_S,
) -> bool:
    """True when a credential-recovery round failed too fast to be a normal token TTL.

    A recovery round is considered a normal lifecycle expiry (not rapid) when:
    - it ran for at least ``fast_fail_window_s`` seconds, OR
    - it received a fresh credential whose recorded expiry was strictly in the
      future at launch (and strictly later than the prior round's expiry, when
      known) and the round ran until that expiry time arrived.
    """
    if max(0.0, duration_s) >= fast_fail_window_s:
        return False
    exp_ts = _parse_utc_timestamp(credential_expires_at)
    if exp_ts is None:
        return True
    prev_ts = _parse_utc_timestamp(previous_expires_at)
    if prev_ts is not None and exp_ts <= prev_ts:
        return True
    if exp_ts <= started_wall_s:
        return True
    return ended_wall_s < exp_ts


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
            f"The --type value must be 'queue' or 'history', got {view!r}.",
            next_steps=("Run 'snow-agent task list --help' to see the two views.",),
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
    """One page of one list view: the live queue or the terminal history.

    queue (default) holds the non-terminal tasks in execution order and pages
    by position (its order is live); history holds completed/cancelled tasks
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
            top_seq = max(
                effective_store.max_seq(), task_archive.max_archived_seq(effective_store)
            )
        hot_rows = effective_store.page_tasks(
            project_key=project_key,
            limit=page_size,
            top_seq=top_seq,
            last_seq=last_seq,
            states=TERMINAL_STATES,
        )
        archived_entries = task_archive.page_archived(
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
                tasks.append(
                    {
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
                )
            if len(tasks) > page_size:
                break
        has_more = len(tasks) > page_size
        tasks = tasks[:page_size]
        next_cursor = None
        if has_more:
            next_cursor = _encode_cursor(
                {
                    "v": 1,
                    "type": "history",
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
    for name in ("task", "attempts", "reports", "repos", "steps", "request"):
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
    steps = snapshots.get("steps") or []
    commits = [
        {"repo": step["detail"]["repo"], "parent": step["detail"]["parent"],
         "head": step["detail"]["head"]}
        for step in steps if step.get("kind") == "commit_done"
    ] + [
        {"repo": step["detail"]["repo"], "no_change": True}
        for step in steps if step.get("kind") == "no_change"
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
        "started_at": manifest.get("started_at"),
        "terminal_at": manifest.get("terminal_at"),
        "title": manifest.get("title"),
        "source_path": manifest.get("source_path"),
        "session": session,
        "preflight_commits": _preflight_commits_from_steps(steps),
        "commits": commits,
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


# ---- stop / pause / cancel / delete ---------------------------------------------


def pending_stop_action(task: dict[str, Any]) -> str | None:
    """The pending pause/cancel/delete request, including legacy cancel flags."""
    action = task.get("stop_request")
    if action in ("pause", "cancel", "delete"):
        return action
    if task.get("cancel_requested"):
        return "cancel"
    return None


def stop_task_agents(store: TaskStore, task: dict[str, Any]) -> None:
    """Stop every agent process group this task ever started."""
    stop_sequence = agent_adapters.stop_sequence(task["agent"])
    for stage in ("preflight", "implement", "commit"):
        attempt = store.active_attempt(task["task_id"], stage)
        pgid = attempt.get("agent_pid") if attempt else None
        if not pgid:
            continue
        if not (process_alive(pgid, attempt.get("agent_started_at")) or group_alive(int(pgid))):
            continue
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


def agent_groups_stopped(
    store: TaskStore, task: dict[str, Any], *, extra_pgids: tuple[int, ...] = ()
) -> bool:
    """True once no agent process group of this task is alive."""
    for stage in ("preflight", "implement", "commit"):
        attempt = store.active_attempt(task["task_id"], stage)
        pgid = attempt.get("agent_pid") if attempt else None
        if pgid and group_alive(int(pgid)):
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
        if agent_groups_stopped(
            store, store.get_task(task["task_id"]), extra_pgids=extra_pgids
        ):
            return True
        time.sleep(0.5)
    return agent_groups_stopped(
        store, store.get_task(task["task_id"]), extra_pgids=extra_pgids
    )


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
        status = task_git.run_git(repo_path, "status", "--porcelain")
        if not status.strip():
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
    try:
        rollback = rollback_task_changes(store, task)
    except SnowError:
        raise
    if rollback:
        store.add_step(
            task_id, task["stage"], "stop_rollback",
            {"action": action, "repos": rollback},
        )
        if action == "pause":
            # The rollback destroyed the work the accepted implementation
            # report describes; a later resume must re-run the implementation
            # instead of committing a snapshot that no longer exists.
            report = store.latest_report(task_id, "implemented")
            if report is not None:
                store.add_step(
                    task_id, task["stage"], "pause_rollback_invalidated",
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
            task_id, task["stage"], "cancel_verified",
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
                    task_id, task["stage"], "pause_recorded",
                    {"previous_state": task["state"]},
                )
                return {"task_id": task_id, "state": "paused", "paused_now": True}
            store.add_step(
                task_id, task["stage"], "cancel_verified",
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
    fds: list[int] = []
    try:
        for kind, keys in (("proj", proj_keys), ("repo", repo_keys)):
            for key in keys:
                digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:20]
                path = store.locks_dir / f"{kind}-{digest}.lock"
                store.locks_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    os.close(fd)
                    # A live worker owns a lock: it will observe the request.
                    store.request_stop(task_id, action)
                    return {
                        "task_id": task_id,
                        "state": store.get_task(task_id)["state"],
                        "accepted": True,
                        "note": (
                            "Stop request recorded; the task's worker finishes"
                            f" the {action}."
                        ),
                    }
                fds.append(fd)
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
                    "Stop the remaining processes yourself, then run the same"
                    " command again.",
                ),
            )
        return complete_stop(store, task_id, action)
    finally:
        for fd in fds:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass


def pause_task(task_id: str, *, store: TaskStore | None = None) -> dict[str, Any]:
    """Pause a task: stop it, roll back its own changes, release the queue."""
    effective_store = store or TaskStore()
    effective_store.init()
    task = effective_store.get_task(task_id)
    if task["state"] in TERMINAL_STATES:
        raise SnowError(
            "invalid_task_state",
            f"Task {task_id} is already {task['state']}; pause applies to"
            " queued, running, paused, blocked or unknown tasks.",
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
            task_id, task["stage"], "cancel_verified",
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


def record_execution_failure(
    store: TaskStore,
    task_id: str,
    reason: str,
    detail: dict[str, Any] | None,
) -> dict[str, Any]:
    """Converge one failed execution: bounded retry with backoff, else paused."""
    detail = dict(detail or {})
    if reason in NON_RETRYABLE_REASONS:
        current = store.find_task(task_id)
        if current is None:
            return {"action": "paused", "reason": reason, "non_retryable": True}
        stage = current["stage"]
        store.set_paused(task_id, reason, detail)
        store.add_step(
            task_id, stage, "attempt_failed",
            {"reason": reason, "action": "paused", "non_retryable": True},
        )
        return {"action": "paused", "reason": reason, "non_retryable": True}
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


def resume_task(task_id: str, *, store: TaskStore | None = None) -> dict[str, Any]:
    """Verify a paused/blocked/unknown task and requeue it at the queue tail.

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
            f"Task {task_id} is {task['state']}; resume applies to paused,"
            " blocked or unknown tasks.",
            next_steps=(f"Poll 'snow-agent task show {task_id}' instead.",),
        )
    if task["state"] in TERMINAL_STATES:
        raise SnowError(
            "invalid_task_state",
            f"Task {task_id} is {task['state']}; terminal tasks are never restarted.",
            next_steps=("Submit a new task to redo the work.",),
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
    effective_store.update_task(
        task_id,
        resume_granted=1,
        attempt_count=0,
        blocked_reason=None,
        blocked_detail=None,
        stop_request=None,
        cancel_requested=0,
    )
    return {
        "task_id": task_id,
        "state": "queued",
        "stage": verdict.get("stage", task["stage"]),
        "verification": verdict,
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


def _attempt_budget_left(task: dict[str, Any]) -> bool:
    """Whether the current recovery cycle may still execute once more."""
    return int(task.get("attempt_count") or 0) < MAX_TASK_ATTEMPTS


def implementation_invalidated(store: TaskStore, task_id: str) -> bool:
    """Whether a pause rollback destroyed the accepted implementation report's work."""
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
    ``blocked`` (needs human verification first) or ``pause`` (the bounded
    retry budget is spent; the task parks in paused for a user resume).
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
                    "action": "pause",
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
            if not _attempt_budget_left(task):
                return {
                    "action": "pause",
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

    # paused / blocked / unknown: resume-side verification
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
        recovered = _git_recovery(effective_store, task)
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
