"""One turn's provisional model view. Original offsets never include the primer."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Sequence
from typing import Any

from .agent_context import (
    LOCAL_TARGET_PERCENT,
    TARGET_PERCENT,
    PreparedRequest,
    message_tokens,
    prepare_request,
    reply_reserve,
)
from .agent_events import CompactionProgress, UsageUpdated
from .agent_evidence import EvidencePolicy
from .agent_result_compaction import compact_results
from .agent_summary import Checkpoint, SummaryReport, is_instruction, summarize
from .agent_usage import SessionUsageTracker, estimate_text_tokens
from .model_messages import NeutralMessage, ToolResultPart

MIN_SAVING = 64
RETRY_GROWTH_PERCENT = 5


def _boundary(
    messages: Sequence[NeutralMessage],
    request: PreparedRequest,
    old: Checkpoint | None,
    turn_start: int,
) -> int | None:
    # The most recent assistant step and all outstanding inputs stay intact.
    # A completed answer preceding a fresh user turn may be summarized.
    start = old.end if old else 0
    last = next((i for i in reversed(range(len(messages))) if messages[i].role == "assistant"), -1)
    if last < 0:
        return None
    stop = last
    if last < turn_start and last + 1 < len(messages) and messages[last + 1].role == "user":
        stop += 1
    budget = request.budget
    goal = budget.context_window or budget.input_tokens
    target = goal * TARGET_PERCENT // 100
    if budget.input_tokens <= target:
        target = budget.input_tokens * TARGET_PERCENT // 100
    # Estimate space for a merged summary before it exists. Actual savings
    # are checked against the fully prepared replacement before adoption.
    old_size = estimate_text_tokens(old.text) if old else 0
    saving = 0
    cuts = set(request.cut_points)
    shift = len(request.messages) - len(messages)
    best = None
    for i in range(start, stop):
        if not is_instruction(messages[i]):
            saving += message_tokens(request.messages[i + shift])
        if i + 1 not in cuts or messages[i].role == "user" or saving < MIN_SAVING:
            continue
        best = i + 1
        if budget.input_tokens - saving - old_size + min(512, target // 4) <= target:
            break
    return best


class Compactor:
    def __init__(
        self,
        checkpoint: Checkpoint | None,
        tracker: SessionUsageTracker,
        private_names=(),
        *,
        replacements: dict[int, NeutralMessage] | None = None,
    ):
        self.private_names = private_names
        self.current = checkpoint
        self.tracker = tracker
        self.replacements = replacements or {}
        self._attempted: set[tuple[int, int]] = set()
        self._retry_at = 0
        self._tool_sizes: dict[ToolResultPart, int] = {}
        self._lead: tuple[NeutralMessage, ...] = ()
        self._insertions: dict[int, tuple[NeutralMessage, ...]] = {}

    def _count_message(self, message: NeutralMessage) -> int:
        # Original result parts contain only immutable strings. Avoid parsing
        # and rendering the entire result history again for each budget.
        if message.role == "tool" and len(message.parts) == 1:
            part = message.parts[0]
            if isinstance(part, ToolResultPart) and part.request_text is None:
                if part not in self._tool_sizes:
                    self._tool_sizes[part] = message_tokens(message)
                return self._tool_sizes[part]
        return message_tokens(message)

    def policy(self, key: str) -> EvidencePolicy:
        return EvidencePolicy(key, self.private_names)

    def prepare(self, history, primer_count, tools, checkpoint=None, *, replacements=None):
        summary = checkpoint or self.current
        window = self.tracker.context_window
        return prepare_request(
            history,
            tools,
            primer_count=primer_count,
            context_window=window,
            reserved_tokens=reply_reserve(window),
            covered=summary.end if summary else 0,
            prefix=summary.prefix(history[primer_count:], tools) if summary else (),
            lead=self._lead,
            insertions=self._insertions,
            replacements=self.replacements if replacements is None else replacements,
            count_message=self._count_message,
        )

    async def process(
        self,
        history: Sequence[NeutralMessage],
        primer_count: int,
        tools,
        adapter,
        key,
        thinking,
        cancel: asyncio.Event,
        *,
        turn_start: int = 0,
        overflow_size: int | None = None,
        manual: bool = False,
        save: Callable[[Checkpoint], None] | None = None,
        project: Any = None,
    ) -> AsyncIterator[CompactionProgress | UsageUpdated]:
        covered = self.current.end if self.current else 0
        if project is None:
            self._lead, self._insertions = (), {}
        else:
            self._lead, self._insertions = project.blocks(covered)
        # Budget the view already sent. Keep its prefix stable until pressure returns.
        self.request = self.prepare(history, primer_count, tools)
        trigger = self.request.budget.input_budget
        before = self.request.budget.input_tokens
        over = trigger is not None and max(before, self.tracker.context_tokens or 0) >= trigger
        if not manual and overflow_size is None and not over:
            return

        recall = any(t.get("name") == "HistoryRead" for t in self.request.tools)
        try:
            policy = self.policy(key() if callable(key) else key)
        except Exception:
            yield CompactionProgress("failed", before, before, "Summary credentials unavailable.")
            return
        replacements = await asyncio.to_thread(
            compact_results,
            history[primer_count:],
            covered,
            self.request.cut_points,
            policy,
            recall,
            cancel.is_set,
        )
        if cancel.is_set():
            yield CompactionProgress("cancelled", before, before)
            return
        reduction = None
        if replacements and replacements != self.replacements:
            reduced = self.prepare(history, primer_count, tools, replacements=replacements)
            if before - reduced.budget.input_tokens >= MIN_SAVING:
                self.request = reduced
                self.replacements = replacements
                reduction = CompactionProgress(
                    "reduced",
                    before,
                    reduced.budget.input_tokens,
                    "Local tool result excerpts.",
                    len(replacements),
                )
        after = self.request.budget.input_tokens
        window = self.request.budget.context_window
        automatic = not manual and overflow_size is None
        pressure = max(after, self.tracker.context_tokens or 0)
        # A tool batch can move the cut by a few messages without materially
        # changing the failed summary. Still apply local savings on every step.
        if automatic and pressure < self._retry_at:
            return
        if reduction:
            yield reduction
        # Leave room for more steps before rewriting the request prefix again.
        if automatic and window is not None:
            if after < before and after <= window * LOCAL_TARGET_PERCENT // 100:
                return
        if not manual and overflow_size is not None and overflow_size - after >= MIN_SAVING:
            return
        before = after
        messages = history[primer_count:]
        end = _boundary(messages, self.request, self.current, turn_start)
        if end is None:
            yield CompactionProgress(
                "skipped",
                before,
                before,
                "No older work can be reduced without splitting the latest step or user input.",
            )
            return
        attempt = (self.current.end if self.current else 0, end)
        if attempt in self._attempted:
            return
        self._attempted.add(attempt)
        if automatic and window:
            self._retry_at = pressure + max(MIN_SAVING, window * RETRY_GROWTH_PERCENT // 100)
        yield CompactionProgress("started", before, before)
        candidate = None
        report = SummaryReport()
        try:
            candidate = await summarize(
                adapter,
                policy,
                thinking,
                self.tracker,
                cancel,
                messages,
                self.request.cut_points,
                self.current,
                end,
                manual=manual,
                report=report,
            )
        except Exception:
            # Optional model failures, including limits, never become a pending task.
            report.rejected = "Summary request failed."
        if cancel.is_set():
            yield CompactionProgress("cancelled", before, before)
        elif candidate is None:
            reason = report.rejected or "No summary was returned."
            if automatic:
                reason += " Continuing with existing context."
            yield CompactionProgress(
                "skipped" if automatic else "failed",
                before,
                before,
                reason,
            )
        else:
            # Duplicate references always point forward. Reuse the same
            # surviving excerpts so this comparison measures only the fold.
            smaller = self.prepare(history, primer_count, tools, candidate)
            after = smaller.budget.input_tokens
            if before - after < MIN_SAVING:
                yield CompactionProgress("skipped", before, before, "Insufficient savings.")
            else:
                if save is not None:
                    save(candidate)
                self.current, self.request = candidate, smaller
                self._retry_at = 0
                self.replacements = {
                    index: message
                    for index, message in self.replacements.items()
                    if index >= candidate.end
                }
                self.tracker.estimate_context(after)
                yield CompactionProgress("completed", before, after, report.completed)
        yield UsageUpdated(self.tracker.snapshot())
