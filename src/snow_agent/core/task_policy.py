"""Workflow names, project identity and execution recovery bounds."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

from .errors import SnowError

WORKFLOW = "coding"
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
# Credential-expiry auto-recovery convergence bounds (ZCode gateway token expiry).
CREDENTIAL_FAST_FAIL_WINDOW_S = env_float("SNOW_CREDENTIAL_FAST_FAIL_S", 60.0)
CREDENTIAL_RAPID_DELAY_S = env_float("SNOW_CREDENTIAL_RAPID_DELAY_S", 2.0)
MAX_RAPID_CREDENTIAL_FAILURES = 2
# Blocked reasons that mean "verify later", not a failed execution: the daemon
# rechecks them and they never consume the retry budget.
VERIFY_BLOCK_REASONS = frozenset(
    {
        "agent_processes_alive",
        "agent_process_alive",
        "stop_verify_failed",
        # Delivery merge-back waits in history until a person or a resumed
        # verification clears it. Retrying would not make the branch match.
        "delivery_target_required",
        "delivery_target_unverified",
        "delivery_advanced",
        "delivery_diverged",
        "delivery_missing",
        "delivery_worktree_dirty",
        "delivery_catchup_failed",
        "delivery_incomplete",
        "delivery_target_conflict",
    }
)
# Deterministic problems a retry cannot solve: after confirming the processes
# are stopped the task fails immediately with repair guidance. Unknown codes
# stay inside the bounded budget instead of looping forever.
NON_RETRYABLE_REASONS = frozenset(
    {
        "restore_conflict",
        "ipc_socket_path_too_long",
        "ipc_socket_dir_unsafe",
        "pending_commit_mismatch",
        "commit_hash_mismatch",
        "commit_precondition_failed",
        "repository_set_changed",
        "baseline_drift",
        "plan_snapshot_mismatch",
        "addendum_snapshot_mismatch",
        "project_not_git",
        "submodule_unsupported",
        "git_operation_in_progress",
        "invalid_cwd",
        "unknown_stage",
        "report_conflict",
        "invalid_evidence",
        "change_list_mismatch",
        "credential_expired",
        "workspace_trust_required",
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


def is_free_workflow(workflow: str | None) -> bool:
    """True when the task is delegation only, with no commit pipeline."""
    return workflow == FREE_WORKFLOW


def normalize_workflow(workflow: str | None) -> str | None:
    """Current workflow name; maps the legacy ``code-change`` to ``coding``."""
    if workflow is None:
        return None
    return LEGACY_WORKFLOW_NAMES.get(workflow, workflow)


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
