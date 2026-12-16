"""Bounded, per-input stall detection at paired tool boundaries."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
from statistics import median

from .agent_history import PAGE_BYTES
from .agent_progress_state import STALL_REASONS, ProgressSnapshot
from .agent_tool_results import PAGED_TOOLS, serialized_bytes
from .model_messages import RequestMetrics


@dataclass(frozen=True)
class _Batch:
    advanced: bool
    source: bytes | None
    tokens: int | None
    goal_progress: bool = False


class StallMonitor:
    """Only completed work counts. Recovery feeds the same observations again."""

    def __init__(self) -> None:
        self.window: deque[_Batch] = deque(maxlen=24)
        self.delivery_grace = False
        self.idle = self.failed = self.repeated = self.empty = self.off_goal = 0
        self.sparse = 0
        self.cost_warning: tuple[int, float] | None = None
        self.baseline: float | None = None
        self.warning: str | None = None
        self.stop: str | None = None

    async def wait_for_result(self, background, inbox, cancel: asyncio.Event) -> None:
        """Stop issuing model requests while real work can still provide evidence."""
        if not (self.stop and background and background.has_running) or self.delivery_grace:
            return
        tasks = (
            asyncio.create_task(background.wait_for_change(cancel_event=cancel)),
            asyncio.create_task(inbox.wait_for_steer()),
        )
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def annotate(self, name: str, result: dict, limit: int) -> dict:
        """One diagnostic on the next batch, without displacing any real output."""
        if not self.warning:
            return result
        note = f"stall_warning={self.warning} ({STALL_REASONS[self.warning]})"
        if result.get("note"):
            note = f"{result['note']} {note}"
        annotated = dict(result, note=note)
        if name in ("HistoryRead", "HistorySearch"):
            limit = PAGE_BYTES
        elif name in PAGED_TOOLS:
            return annotated
        if serialized_bytes(annotated) <= limit:
            return annotated
        return result

    def observe(
        self, step: ProgressSnapshot, source: bytes | None, metrics: RequestMetrics | None
    ) -> None:
        self.warning = self.stop = None
        goal_progress = step.goal_relation in ("advancing", "hypothesis_eliminated")
        if step.advanced:
            self.delivery_grace = False
        self.idle = 0 if step.advanced else self.idle + 1
        self.failed = self.failed + 1 if self.idle and step.failures else 0
        self.repeated = self.repeated + 1 if self.idle and step.repeated_failures else 0
        self.empty = self.empty + 1 if self.idle and step.empty_searches else 0
        self.off_goal = (
            self.off_goal + 1 if self.idle and step.goal_relation == "unrelated" else 0
        )

        tokens = None
        if metrics:
            tokens = metrics.reasoning_tokens
            if tokens is None:
                tokens = metrics.output_tokens
        self.window.append(_Batch(step.advanced, source, tokens, goal_progress=goal_progress))
        recent = list(self.window)
        self._check_cost(recent, step.batch)

        # A few isolated hits must not mask a long run of mostly stale batches.
        sparse = (
            not goal_progress
            and len(recent) >= 18
            and sum(item.advanced for item in recent) * 4 <= len(recent)
        )
        self.sparse = self.sparse + 1 if sparse else 0
        for reason, count, warn, stop in (
            ("repeated_failure", self.repeated, 3, 6),
            ("off_goal_exploration", self.off_goal, 2, 4),
            ("tool_failures", self.failed, 5, 10),
            ("empty_search", self.empty, 8, 16),
            ("no_progress", self.idle, 8, 16),
            ("sparse_progress", self.sparse, 1, 7),
        ):
            if count >= stop and self.idle:
                self.stop = reason
                return
            if count == warn and not self.warning:
                self.warning = reason

    def _check_cost(self, recent: list[_Batch], batch: int) -> None:
        """Require sustained high cost and continued breadth, including after warning."""
        if len(recent) < 16:
            return
        tail = recent[-6:]
        # Systematic hypothesis elimination or confirmed goal progress is productive work.
        if any(item.goal_progress for item in tail):
            self.cost_warning = None
            return
        if self.baseline is None:
            first = [b.tokens for b in recent[:4] if b.tokens is not None]
            self.baseline = median(first) if len(first) >= 3 else 4096
        threshold = min(4096, max(1024, 3 * self.baseline))
        costs = [b.tokens for b in tail if b.tokens is not None]
        if (
            len({b.source for b in recent[-16:] if b.source}) < 8
            or len({b.source for b in tail if b.source}) < 4
            or sum(cost >= threshold for cost in costs) < 4
        ):
            self.cost_warning = None
            return

        # Even a very expensive review can be productive. Compare disjoint
        # windows and require sustained *further* growth after the warning.
        if self.cost_warning is None:
            self.warning = "costly_exploration"
            self.cost_warning = (batch, median(costs))
            return
        warned_at, reference = self.cost_warning
        if batch >= warned_at + 6 and sum(c >= 1.5 * reference for c in costs) >= 4:
            self.stop = "rising_exploration_cost"
