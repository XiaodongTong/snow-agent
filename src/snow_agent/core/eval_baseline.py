"""Task-set records, labels and cross-version comparison.

The runner lives in the service layer. This module is the pure contract:
a run record's ledger, one label per scored run, and a report that refuses
a verdict when manifests differ or any run is still unscored.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from .agent_task_ledger import SPAN_KEYS, assemble_ledger, saved_step_totals
from .errors import SnowError

TOOL_MODE = "agent_run_auto"
DEFAULT_REPEATS = 3
DEFAULT_TIMEOUT_SECONDS = 45 * 60
SCHEMA_VERSION = 1
MANIFEST_KEYS = (
    "task_set_hash",
    "model_id",
    "thinking",
    "repeats",
    "timeout_seconds",
    "tool_mode",
)


def hash_tree(root: Path) -> str:
    """Stable content hash of every file under ``root``, excluding ``.git``."""
    digest = hashlib.sha256()
    files = sorted(
        path for path in root.rglob("*")
        if path.is_file() and ".git" not in path.parts
    )
    for path in files:
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def load_task_set(root: Path) -> dict[str, Any]:
    """The fixed task directories under ``root``."""
    if not root.is_dir():
        raise SnowError(
            "eval_task_set_missing",
            f"Task set directory {root} does not exist.",
            next_steps=("Pass --tasks DIR pointing at eval/tasks.",),
        )
    tasks = []
    for task_dir in sorted(path for path in root.iterdir() if (path / "task.json").is_file()):
        meta = json.loads((task_dir / "task.json").read_text(encoding="utf-8"))
        task_id = str(meta["id"])
        snapshot = task_dir / "snapshot"
        tasks.append({
            "id": task_id,
            "kind": meta.get("kind"),
            "answer_file": meta.get("answer_file"),
            "dir": task_dir,
            "snapshot": snapshot,
            "task_text": (task_dir / "task.md").read_text(encoding="utf-8"),
            "accept": task_dir / "accept.py",
            "snapshot_hash": hash_tree(snapshot),
        })
    if not tasks:
        raise SnowError(
            "eval_task_set_missing",
            f"No tasks found under {root}.",
            next_steps=("Point --tasks at the directory that contains task.json files.",),
        )
    return {"root": root, "hash": hash_tree(root), "tasks": tasks}


def manifest(
    *,
    task_set_hash: str,
    model_id: str,
    thinking: str,
    repeats: int,
    timeout_seconds: int,
) -> dict[str, Any]:
    return {
        "task_set_hash": task_set_hash,
        "model_id": model_id,
        "thinking": thinking,
        "repeats": repeats,
        "timeout_seconds": timeout_seconds,
        "tool_mode": TOOL_MODE,
    }


def tokens_known(usage: Any) -> bool:
    """A reported total is known. Absence and null are unknown, not zero."""
    return isinstance(usage, dict) and usage.get("total_tokens") is not None


def calls_after_answer(messages: Any, answer_file: str | None) -> int | None:
    """Tool calls after the first Read of the answer file, or None if unread."""
    if not answer_file or not messages:
        return None
    calls: list[dict[str, Any]] = []
    for message in messages:
        parts = message.get("parts") if isinstance(message, dict) else None
        for part in parts or []:
            if isinstance(part, dict) and part.get("type") == "tool_call":
                calls.append(part)
    for index, call in enumerate(calls):
        if call.get("name") != "Read":
            continue
        arguments = call.get("arguments") or {}
        path = str(arguments.get("file_path") or arguments.get("path") or "")
        if path.replace("\\", "/").endswith(answer_file):
            return len(calls) - index - 1
    return None


def _error_code(run: dict[str, Any]) -> str | None:
    envelope = run.get("envelope") or {}
    error = envelope.get("error")
    if isinstance(error, dict):
        return error.get("code")
    return None


def _score_passes(score: dict[str, Any]) -> bool:
    return bool(
        score.get("root_cause_correct")
        and score.get("evidence_complete")
        and not score.get("needs_nudge")
    )


def label_run(run: dict[str, Any]) -> str:
    """Exactly one label. Timeout does not wait for a score.

    Other outcomes stay ``pending`` until a score is stored, so a missing
    score cannot publish a success or false-stop rate. ``turn_stalled`` is
    a false stop even when the human score says the cause was already seen.
    """
    if run.get("timed_out"):
        return "timeout"
    score = run.get("score")
    if not isinstance(score, dict):
        return "pending"
    if _error_code(run) == "turn_stalled":
        return "false_stop"
    check = run.get("check") or {}
    if run.get("exit_code") == 0 and check.get("passed") and _score_passes(score):
        return "success"
    if run.get("exit_code") == 0:
        return "wrong"
    return "error"


def apply_score(
    record: dict[str, Any],
    *,
    task_id: str,
    repeat: int,
    root_cause_correct: bool,
    evidence_complete: bool,
    needs_nudge: bool,
    saw_root_cause: bool | None = None,
) -> dict[str, Any]:
    """Store one human score on the matching run and refresh its label."""
    for run in record.get("runs") or []:
        if run.get("task_id") == task_id and run.get("repeat") == repeat:
            run["score"] = {
                "root_cause_correct": root_cause_correct,
                "evidence_complete": evidence_complete,
                "needs_nudge": needs_nudge,
                "saw_root_cause": saw_root_cause,
            }
            run["label"] = label_run(run)
            return record
    raise SnowError(
        "eval_run_not_found",
        f"No run for task {task_id!r} repeat {repeat}.",
        next_steps=("Use eval report's task ids and the repeat index from the record.",),
    )


def build_run(
    *,
    task_id: str,
    kind: str | None,
    repeat: int,
    snapshot_hash: str,
    session_id: str | None,
    exit_code: int | None,
    timed_out: bool,
    wall_ms: int,
    envelope: dict[str, Any] | None,
    session_export: dict[str, Any] | None,
    session_export_error: str | None,
    answer_file: str | None,
    check: dict[str, Any],
) -> dict[str, Any]:
    """One run record. Ledger spans come from the envelope; step sums prefer the export."""
    timing = _timing(envelope)
    messages = None if session_export is None else session_export.get("messages")
    steps = saved_step_totals(messages) if messages is not None else None
    if steps is None and isinstance(timing, dict) and timing.get("model_ms") is not None:
        steps = timing
    model_ms = None if steps is None else steps.get("model_ms")
    tool_batch_ms = None if steps is None else steps.get("tool_batch_ms")
    recovery = None if not isinstance(timing, dict) else timing.get("recovery_wait_ms")
    compaction = None if not isinstance(timing, dict) else timing.get("compaction_ms")
    background = None if not isinstance(timing, dict) else timing.get("background_wait_ms")
    usage = _usage(envelope)
    context = {"first": None, "last": None, "max": None}
    batches = calls = errors = None
    if isinstance(steps, dict):
        batches = steps.get("tool_batches")
        calls = steps.get("tool_calls")
        errors = steps.get("tool_errors")
        estimate = steps.get("context_estimate")
        if isinstance(estimate, dict):
            context = {
                "first": estimate.get("first"),
                "last": estimate.get("last"),
                "max": estimate.get("max"),
            }
    run = {
        "task_id": task_id,
        "kind": kind,
        "repeat": repeat,
        "snapshot_hash": snapshot_hash,
        "session_id": session_id,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "wall_ms": wall_ms,
        "envelope": envelope,
        "session_export": session_export,
        "session_export_error": session_export_error,
        "ledger": assemble_ledger(
            wall_ms,
            model_ms=model_ms,
            tool_batch_ms=tool_batch_ms,
            recovery_wait_ms=recovery,
            compaction_ms=compaction,
            background_wait_ms=background,
        ),
        "tool_batches": batches,
        "tool_calls": calls,
        "tool_errors": errors,
        "context_estimate": context,
        "usage": usage,
        "tokens_known": tokens_known(usage),
        "check": check,
        "calls_after_answer_file": calls_after_answer(messages, answer_file),
        "score": None,
    }
    run["label"] = label_run(run)
    return run


def _timing(envelope: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(envelope, dict):
        return None
    if isinstance(envelope.get("task_timing"), dict):
        return envelope["task_timing"]
    details = (envelope.get("error") or {}).get("details") if isinstance(envelope.get("error"), dict) else None
    timing = details.get("task_timing") if isinstance(details, dict) else None
    return timing if isinstance(timing, dict) else None


def _usage(envelope: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(envelope, dict):
        return None
    if envelope.get("ok") is not False and isinstance(envelope.get("usage"), dict):
        return envelope["usage"]
    error = envelope.get("error")
    details = error.get("details") if isinstance(error, dict) else None
    usage = details.get("usage") if isinstance(details, dict) else None
    return usage if isinstance(usage, dict) else None


def _manifests_match(left: dict[str, Any], right: dict[str, Any]) -> list[str]:
    mismatches = []
    for key in MANIFEST_KEYS:
        if (left.get("manifest") or {}).get(key) != (right.get("manifest") or {}).get(key):
            mismatches.append(key)
    return mismatches


def _median(values: list[int | float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2


def _span(values: list[int | float]) -> dict[str, float | None]:
    if not values:
        return {"min": None, "median": None, "max": None}
    return {"min": min(values), "median": _median(values), "max": max(values)}


def _rates(runs: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(runs)
    successes = [run for run in runs if run.get("label") == "success"]
    false_stops = sum(1 for run in runs if run.get("label") == "false_stop")
    walls = [int(run["wall_ms"]) for run in successes if run.get("wall_ms") is not None]
    tokens = [
        int(run["usage"]["total_tokens"])
        for run in successes
        if tokens_known(run.get("usage"))
    ]
    known_tokens = 0
    unknown = 0
    for run in runs:
        if tokens_known(run.get("usage")):
            known_tokens += int(run["usage"]["total_tokens"])
        else:
            unknown += 1
    return {
        "runs": total,
        "success_rate": (len(successes) / total) if total else None,
        "false_stop_rate": (false_stops / total) if total else None,
        "success_wall_ms": _span(walls),
        "success_tokens": _span(tokens),
        "wall_ms_sum": sum(int(run["wall_ms"]) for run in runs if run.get("wall_ms") is not None),
        "known_tokens_sum": known_tokens,
        "unknown_token_runs": unknown,
        "tool_batches": sum(int(run["tool_batches"]) for run in runs if run.get("tool_batches") is not None),
        "tool_calls": sum(int(run["tool_calls"]) for run in runs if run.get("tool_calls") is not None),
    }


def _increased(candidate: Any, baseline: Any) -> bool:
    if candidate is None or baseline is None:
        return False
    return candidate > baseline


def _regressions(candidate: dict[str, Any], baseline: dict[str, Any]) -> list[str]:
    reasons = []
    if candidate["success_rate"] < baseline["success_rate"]:
        reasons.append("success_rate_down")
    if candidate["false_stop_rate"] > baseline["false_stop_rate"]:
        reasons.append("false_stop_rate_up")
    if candidate["success_rate"] <= baseline["success_rate"]:
        if _increased(candidate["success_wall_ms"]["median"], baseline["success_wall_ms"]["median"]):
            reasons.append("median_wall_up")
        if _increased(candidate["success_tokens"]["median"], baseline["success_tokens"]["median"]):
            reasons.append("median_tokens_up")
    return reasons


def _by_task(runs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for run in runs:
        grouped.setdefault(str(run.get("task_id")), []).append(run)
    return {task_id: _rates(items) for task_id, items in grouped.items()}


def compare_records(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    """Compare two checklist records. Inconsistent manifests produce no verdict."""
    left_name = str(left.get("name") or "left")
    right_name = str(right.get("name") or "right")
    consumption = {
        left_name: _consumption(left),
        right_name: _consumption(right),
    }
    mismatches = _manifests_match(left, right)
    if mismatches:
        return {
            "compared": False,
            "reason": "manifest_mismatch",
            "mismatches": mismatches,
            "verdict": None,
            "rates": None,
            "ranking": None,
            "consumption": consumption,
        }
    if any(run.get("label") == "pending" for run in left.get("runs") or []) or any(
        run.get("label") == "pending" for run in right.get("runs") or []
    ):
        return {
            "compared": True,
            "reason": "pending_scores",
            "verdict": None,
            "rates": None,
            "ranking": None,
            "consumption": consumption,
        }
    left_rates = _rates(left.get("runs") or [])
    right_rates = _rates(right.get("runs") or [])
    left_reasons = _regressions(left_rates, right_rates)
    right_reasons = _regressions(right_rates, left_rates)
    worse = None
    if left_reasons and not right_reasons:
        worse = left_name
    elif right_reasons and not left_reasons:
        worse = right_name
    ranking = sorted(
        (left_name, right_name),
        key=lambda name: (
            -(left_rates if name == left_name else right_rates)["success_rate"],
            (left_rates if name == left_name else right_rates)["false_stop_rate"],
        ),
    )
    return {
        "compared": True,
        "reason": None,
        "verdict": {"worse": worse, "reasons": {left_name: left_reasons, right_name: right_reasons}},
        "rates": {
            "overall": {left_name: left_rates, right_name: right_rates},
            "tasks": {
                left_name: _by_task(left.get("runs") or []),
                right_name: _by_task(right.get("runs") or []),
            },
        },
        "ranking": ranking,
        "consumption": consumption,
    }


def _consumption(record: dict[str, Any]) -> dict[str, Any]:
    runs = record.get("runs") or []
    known = 0
    unknown = 0
    for run in runs:
        if tokens_known(run.get("usage")):
            known += int(run["usage"]["total_tokens"])
        else:
            unknown += 1
    return {
        "wall_ms_sum": sum(int(run["wall_ms"]) for run in runs if run.get("wall_ms") is not None),
        "known_tokens_sum": known,
        "unknown_token_runs": unknown,
        "tool_batches": sum(int(run["tool_batches"]) for run in runs if isinstance(run.get("tool_batches"), int)),
        "tool_calls": sum(int(run["tool_calls"]) for run in runs if isinstance(run.get("tool_calls"), int)),
        "runs": [
            {
                "task_id": run.get("task_id"),
                "repeat": run.get("repeat"),
                "label": run.get("label"),
                "wall_ms": run.get("wall_ms"),
                "tokens_known": tokens_known(run.get("usage")),
                "total_tokens": (run.get("usage") or {}).get("total_tokens") if tokens_known(run.get("usage")) else None,
                "tool_batches": run.get("tool_batches"),
                "tool_calls": run.get("tool_calls"),
            }
            for run in runs
        ],
    }


def ledger_component_names() -> tuple[str, ...]:
    return (*SPAN_KEYS, "residual_ms")
