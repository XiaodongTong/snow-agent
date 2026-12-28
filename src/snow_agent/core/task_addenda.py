"""Immutable per-task instruction snapshots and per-attempt delivery receipts."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any

from . import agent_adapters, task_archive
from .errors import SnowError
from .platform_fs import is_symlink_or_junction
from .task_policy import is_free_workflow
from .task_store import TERMINAL_STATES, TaskStore, sha256_hex

MAX_BYTES = 16 * 1024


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
    if marker:
        # A later attempt can legitimately submit exactly the same summary.
        accepted = store.latest_step(task_id, "implementation_accepted")
        if accepted and accepted["id"] > marker["id"]:
            return False
    return (
        marker is not None
        and marker["detail"].get("evidence_sha256") == report["evidence_sha256"]
    )


def validate_message(message: str) -> bytes:
    try:
        data = message.encode("utf-8") if isinstance(message, str) and message.strip() else b""
    except UnicodeError:
        data = b""
    if not data or b"\0" in data or len(data) > MAX_BYTES:
        raise SnowError(
            "invalid_task_input", "An instruction needs non-empty UTF-8 text without NUL.",
            next_steps=("Retry with a non-empty instruction of at most 16 KiB.",),
        )
    return data


def _delivery(state: str, stage: str) -> str:
    if state == "paused":
        return "after_resume"
    if state == "running" and stage in ("implement", "validate"):
        return "immediate"
    return "next_round"


def _receipt(task_id: str, detail: dict[str, Any]) -> dict[str, Any]:
    state, stage = detail["recorded_state"], detail["recorded_stage"]
    return {
        "task_id": task_id, "seq": detail["seq"], "state": state, "stage": stage,
        "delivery": _delivery(state, stage),
    }


def _check_stage(store: TaskStore, task: dict[str, Any]) -> None:
    agent = task["agent"]
    if not agent_adapters.append_mode(agent):
        raise SnowError(
            "append_agent_unsupported", "This agent cannot take additional instructions.",
            details={"agent": agent, "supported": [
                name for name in agent_adapters.adapter_registry()
                if agent_adapters.append_mode(name)
            ]},
            next_steps=("Submit another task after completion, or cancel and resubmit"
                        " with the full instructions.",),
        )
    state, stage = task["state"], task["stage"]
    details = {"state": state, "stage": stage}
    if state in TERMINAL_STATES:
        raise SnowError(
            "invalid_task_state", "The task is already closed.", details=details,
            next_steps=("Submit another task with 'snow-agent delegate submit'.",),
        )
    if state == "queued" or stage == "preflight":
        return
    task_id = task["task_id"]
    if stage in ("implement", "validate"):
        if state != "running" or is_free_workflow(task["workflow"]):
            return
        report = store.latest_report(task_id, "implemented")
        if not report or implementation_invalidated(store, task_id):
            return
        if pending(store, task_id, report["attempt_id"]):
            return  # a queued instruction already superseded this report
    raise SnowError(
        "append_stage_not_allowed", "The task is past implementation.", details=details,
        next_steps=("Wait for the task to finish and submit another task.",),
    )


def append_instruction(
    store: TaskStore, task_id: str, message: str, *, request_id: str | None = None,
) -> dict[str, Any]:
    data = validate_message(message)
    store.init()
    path = None
    try:
        with store.transaction() as tx:
            try:
                task = tx.get_task(task_id)
            except SnowError:
                task = task_archive.find_archived(tx, task_id)
                if not task or task.get("task_id") != task_id:
                    raise
                directory = task_archive.task_archive_dir(tx, task_id)
                entries = [
                    step for step in task_archive.archived_steps(directory)
                    if step["kind"] == "addendum"
                ]
            else:
                entries = tx.steps_for(task_id, kind="addendum")
            if request_id:
                for entry in entries:
                    if entry["detail"]["request_id"] == request_id:
                        return _receipt(task_id, entry["detail"])
            _check_stage(tx, task)
            seq = len(entries) + 1
            relative = f"addenda/{seq:04d}.md"
            directory = tx.task_dir(task_id)
            directory.mkdir(mode=0o700, exist_ok=True)
            target = directory / relative
            target.parent.mkdir(mode=0o700, exist_ok=True)
            if is_symlink_or_junction(target.parent):
                raise OSError("Unsafe addenda directory")
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as f:
                path = Path(f.name)
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            detail = {
                "seq": seq, "file": relative, "sha256": sha256_hex(data), "bytes": len(data),
                "request_id": request_id, "recorded_state": task["state"],
                "recorded_stage": task["stage"],
            }
            tx.add_step(task_id, task["stage"], "addendum", detail)
            # Publish the complete file before releasing the writer. A failed
            # commit can leave an unreferenced file, replaced at the same seq.
            os.replace(path, target)
            return _receipt(task_id, detail)
    except BaseException as exc:
        if path is not None:
            path.unlink(missing_ok=True)
        if isinstance(exc, OSError):
            raise SnowError("task_input_write_failed", "Cannot save the instruction.") from exc
        raise


def read_text(store: TaskStore, task_id: str, detail: dict[str, Any]) -> str:
    try:
        data = (store.task_dir(task_id) / detail["file"]).read_bytes()
        if sha256_hex(data) == detail["sha256"]:
            return data.decode("utf-8")
    except (OSError, UnicodeError):
        pass
    raise SnowError(
        "addendum_snapshot_mismatch", "An instruction snapshot is missing or modified.",
        details={"seq": detail["seq"]},
        next_steps=("Restore the original instruction snapshot before resuming.",),
    )


def record_applied(store: TaskStore, attempt: dict[str, Any], seq: int, mode: str) -> None:
    store.add_step(attempt["task_id"], "implement", "addendum_applied", {
        "attempt_id": attempt["attempt_id"], "seq": seq, "mode": mode,
    })


def applied_seq(steps: list[dict[str, Any]], attempt_id: str | None) -> int:
    return max((
        s["detail"]["seq"] for s in steps if s["kind"] == "addendum_applied"
        and s["detail"]["attempt_id"] == attempt_id
    ), default=0)


def pending(
    store: TaskStore, task_id: str, attempt_id: str | None,
) -> list[dict[str, Any]]:
    entries = store.steps_for(task_id, kind="addendum")
    if not entries:
        return []
    applied = applied_seq(store.steps_for(task_id, kind="addendum_applied"), attempt_id)
    return [s["detail"] for s in entries if s["detail"]["seq"] > applied]


def latest_attempt_id(attempts: list[dict[str, Any]]) -> str | None:
    return next((a["attempt_id"] for a in reversed(attempts) if a["stage"] == "implement"), None)


def require_applied(store: TaskStore, task_id: str, attempt_id: str | None) -> None:
    if pending(store, task_id, attempt_id):
        raise SnowError(
            "addendum_pending", "Additional instructions are pending for this round.",
            next_steps=("Apply the instructions in $SNOW_TASK_DIR/addenda/ and report again"
                        " in this round.",),
        )


def summary(steps: list[dict[str, Any]], attempts: list[dict[str, Any]]) -> dict[str, Any]:
    applied = applied_seq(steps, latest_attempt_id(attempts))
    items = [
        {"seq": s["detail"]["seq"], "created_at": s["created_at"],
         "bytes": s["detail"]["bytes"], "applied": s["detail"]["seq"] <= applied}
        for s in steps if s["kind"] == "addendum"
    ]
    return {"count": len(items), "pending": sum(not item["applied"] for item in items),
            "items": items}
