"""In-process spans that a task ledger combines with process wall clock.

Saved-step fields stay on ``RequestMetrics``. This module only accumulates
what ``agent run`` can see on the event loop it already drives: rate-limit
waits, compaction spans that start at ``started``, and time blocked in
``wait_for_change``. The eval runner subtracts those from the process wall
clock. Goal review and check time are not measured.
"""

from __future__ import annotations

from collections.abc import Awaitable, Mapping
from time import monotonic_ns
from typing import Any

from .agent_events import CompactionProgress, ModelRecoveryWait

_NS_PER_MS = 1_000_000
_COMPACTION_END = frozenset({"completed", "failed", "cancelled", "skipped"})
SPAN_KEYS = (
    "model_ms",
    "tool_batch_ms",
    "recovery_wait_ms",
    "compaction_ms",
    "background_wait_ms",
)


class TaskTiming:
    """One accumulator for a single ``agent run`` process."""

    def __init__(self) -> None:
        self.recovery_wait_ms = 0
        self.compaction_ms = 0
        self.background_wait_ms = 0
        self._recovery_start: int | None = None
        self._compaction_start: int | None = None

    def observe(self, event: object) -> None:
        now = monotonic_ns()
        if isinstance(event, ModelRecoveryWait):
            self._close_recovery(now)
            if event.recovery is not None:
                self._recovery_start = now
            return
        if isinstance(event, CompactionProgress):
            if event.status == "started":
                self._close_compaction(now)
                self._compaction_start = now
            elif event.status in _COMPACTION_END:
                self._close_compaction(now)

    def _close_recovery(self, now: int) -> None:
        if self._recovery_start is None:
            return
        self.recovery_wait_ms += max(0, (now - self._recovery_start) // _NS_PER_MS)
        self._recovery_start = None

    def _close_compaction(self, now: int) -> None:
        if self._compaction_start is None:
            return
        self.compaction_ms += max(0, (now - self._compaction_start) // _NS_PER_MS)
        self._compaction_start = None

    async def await_background(self, awaitable: Awaitable[Any]) -> Any:
        start = monotonic_ns()
        try:
            return await awaitable
        finally:
            self.background_wait_ms += max(0, (monotonic_ns() - start) // _NS_PER_MS)

    def spans(self) -> dict[str, int]:
        return {
            "recovery_wait_ms": self.recovery_wait_ms,
            "compaction_ms": self.compaction_ms,
            "background_wait_ms": self.background_wait_ms,
        }


def _field(holder: Any, name: str) -> Any:
    if holder is None:
        return None
    if isinstance(holder, Mapping):
        return holder.get(name)
    return getattr(holder, name, None)


def _is_assistant(message: Any) -> bool:
    return _field(message, "role") == "assistant"


def saved_step_totals(messages: Any) -> dict[str, Any]:
    """Sums and counts from saved assistant steps.

    Missing ``request_metrics`` are skipped, not treated as zero-duration
    steps. An absent message list is unknown (every numeric field is None).
    """
    unknown = {
        "model_ms": None,
        "tool_batch_ms": None,
        "tool_batches": None,
        "tool_calls": None,
        "tool_errors": None,
        "context_estimate": {"first": None, "last": None, "max": None},
    }
    if messages is None:
        return unknown
    model_ms = 0
    tool_batch_ms = 0
    batches = 0
    calls = 0
    errors = 0
    estimates: list[int] = []
    for message in messages:
        if not _is_assistant(message):
            continue
        metrics = _field(message, "request_metrics")
        if metrics is None:
            continue
        model_ms += int(_field(metrics, "model_ms") or 0)
        tool_batch_ms += int(_field(metrics, "tool_batch_ms") or 0)
        call_count = int(_field(metrics, "tool_call_count") or 0)
        calls += call_count
        errors += int(_field(metrics, "tool_error_count") or 0)
        if call_count > 0:
            batches += 1
        estimate = _field(metrics, "estimated_input_tokens")
        if isinstance(estimate, int) and not isinstance(estimate, bool):
            estimates.append(estimate)
    context = {"first": None, "last": None, "max": None}
    if estimates:
        context = {"first": estimates[0], "last": estimates[-1], "max": max(estimates)}
    return {
        "model_ms": model_ms,
        "tool_batch_ms": tool_batch_ms,
        "tool_batches": batches,
        "tool_calls": calls,
        "tool_errors": errors,
        "context_estimate": context,
    }


def task_timing_payload(timing: TaskTiming, messages: Any) -> dict[str, Any]:
    """The object ``agent run`` puts on the result and on error details."""
    steps = saved_step_totals(messages)
    return {**timing.spans(), **steps}


def assemble_ledger(
    wall_ms: int | None,
    *,
    model_ms: int | None,
    tool_batch_ms: int | None,
    recovery_wait_ms: int | None,
    compaction_ms: int | None,
    background_wait_ms: int | None,
) -> dict[str, Any]:
    """Six components that sum to wall clock when every span was measured.

    Goal review and check time stay ``unmeasured``. They are not written as
    zero. A missing span leaves ``residual_ms`` null instead of absorbing an
    unknown into a fabricated zero.
    """
    parts = (model_ms, tool_batch_ms, recovery_wait_ms, compaction_ms, background_wait_ms)
    residual = None
    complete = wall_ms is not None and all(part is not None for part in parts)
    if complete:
        residual = wall_ms - sum(parts)  # type: ignore[arg-type]
    return {
        "wall_ms": wall_ms,
        "model_ms": model_ms,
        "tool_batch_ms": tool_batch_ms,
        "recovery_wait_ms": recovery_wait_ms,
        "compaction_ms": compaction_ms,
        "background_wait_ms": background_wait_ms,
        "residual_ms": residual,
        "complete": complete,
        "goal_review": "unmeasured",
        "goal_check": "unmeasured",
    }


def ledger_sums_to_wall(ledger: Mapping[str, Any]) -> bool:
    if not ledger.get("complete"):
        return False
    total = sum(int(ledger[key]) for key in (*SPAN_KEYS, "residual_ms"))
    return total == ledger["wall_ms"]
