"""One turn's provisional model view. Original offsets never include the primer."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator, Callable, Sequence
from typing import Any

from .agent_context import (
    TARGET_PERCENT,
    PreparedRequest,
    message_tokens,
    prepare_request,
    reply_reserve,
)
from .agent_events import CompactionProgress, UsageUpdated
from .agent_evidence import EvidencePolicy
from .agent_result_compaction import EarlyCandidates, compact_results
from .agent_summary import Checkpoint, SummaryReport, is_instruction, summarize
from .agent_summary_drift import sources
from .agent_usage import SessionUsageTracker, estimate_text_tokens
from .model_messages import NeutralMessage, TextPart, ToolCallPart, ToolResultPart

MIN_SAVING = 64
EARLY_MIN_SAVING = 512


class _EarlyScan:
    """Track the append-only tail of one turn. Progress can veto, never prove, a cut."""

    def __init__(self, covered: int):
        self.cursor = self.scope = covered
        self.recent = deque([covered] * 4, maxlen=4)
        self.first_batch = covered
        self.batches = self.next_scan = 0
        self.protected: set[int] = set()
        self.advance = None

    def observe(self, messages: Sequence[NeutralMessage]) -> None:
        for i in range(self.cursor, len(messages)):
            message = messages[i]
            if is_instruction(message):
                self.scope = i
                self.advance = None
            if step := message.progress:
                self.protected.update(
                    step.failures,
                    step.changes,
                    step.checks_passed,
                    step.checks_failed,
                    step.checks_due,
                    step.current_passes,
                    step.pending_tools,
                )
                self.advance = step.last_advance
            if message.role == "tool":
                continue
            if any(isinstance(p, ToolCallPart) for p in message.parts):
                if not self.batches:
                    self.first_batch = i
                self.recent.append(i)
                self.batches += 1
            for part in message.parts:
                if isinstance(part, TextPart):
                    self.protected.update(sources(part.text))
        self.cursor = len(messages)

    def candidates(self) -> EarlyCandidates | None:
        if self.batches < self.next_scan or self.batches < 3:
            return None
        # Keep two whole batches across scopes, four within the latest input.
        stop = min(self.recent[-2], max(self.scope, self.recent[0]))
        if stop <= self.first_batch:
            return None
        # Amortize reverse evidence comparisons and changes to a cached prefix.
        self.next_scan = self.batches + min(24, max(6, self.batches // 8))
        keep = self.protected.copy()
        if self.advance is not None:
            keep.add(self.advance)
        return EarlyCandidates(stop, frozenset(keep))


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
        reduce_results: bool = False,
    ):
        self.private_names = private_names
        self.current = checkpoint
        self.tracker = tracker
        self.reduce_results = reduce_results
        self._replacements: dict[int, NeutralMessage] = {}
        self._attempted: set[tuple[int, int]] = set()
        self._early = _EarlyScan(checkpoint.end if checkpoint else 0)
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
        if not self.reduce_results and window and replacements is None:
            # A steer may cite a result after the local pass, before dispatch.
            self._early.observe(history[primer_count:])
            for index in self._early.protected.intersection(self._replacements):
                del self._replacements[index]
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
            replacements=self._replacements if replacements is None else replacements,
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
        # Reuse the adopted local view between scans. Pressure-mode excerpts
        # are recomputed against the full unsummarized tail as before.
        covered_now = self.current.end if self.current else 0
        if project is None:
            self._lead, self._insertions = (), {}
        else:
            self._lead, self._insertions = project.blocks(covered_now)
        raw = self.prepare(
            history, primer_count, tools, replacements={} if self.reduce_results else None
        )
        self.request = raw
        trigger = raw.budget.input_budget
        before = raw.budget.input_tokens
        over = trigger is not None and max(before, self.tracker.context_tokens or 0) >= trigger
        recall = any(t.get("name") == "HistoryRead" for t in raw.tools)
        covered = self.current.end if self.current else 0
        early = None
        if not (manual or overflow_size is not None or over or self.reduce_results):
            if trigger is None or not recall or not raw.cut_points:
                return
            early = self._early.candidates()
            if early is None:
                return
        elif not self.reduce_results and self._replacements:
            raw = self.prepare(history, primer_count, tools, replacements={})
            before = raw.budget.input_tokens
        try:
            policy = self.policy(key() if callable(key) else key)
        except Exception:
            yield CompactionProgress("failed", before, before, "Summary credentials unavailable.")
            return
        replacements = await asyncio.to_thread(
            compact_results,
            history[primer_count:],
            covered,
            raw.cut_points,
            policy,
            recall,
            cancel.is_set,
            early=early,
        )
        if cancel.is_set():
            yield CompactionProgress("cancelled", before, before)
            return
        reduced = (
            self.prepare(history, primer_count, tools, replacements=replacements)
            if replacements
            else raw
        )
        if early is not None:
            # Charge the candidate against the view we would actually send.
            # Never enable pressure excerpts or enter the summary path here.
            if before - reduced.budget.input_tokens < max(EARLY_MIN_SAVING, before // 100):
                return
        if before - reduced.budget.input_tokens >= MIN_SAVING:
            self.request = reduced
            self.reduce_results = early is None
            if replacements != self._replacements:
                yield CompactionProgress(
                    "reduced",
                    before,
                    reduced.budget.input_tokens,
                    "Local tool result excerpts.",
                    len(replacements),
                )
            self._replacements = replacements
        else:
            self._replacements = {}
        if early is not None:
            return
        before = self.request.budget.input_tokens
        if not manual and (
            (overflow_size is not None and overflow_size - before >= MIN_SAVING)
            or (overflow_size is None and (not over or (self._replacements and before < trigger)))
        ):
            return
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
            yield CompactionProgress("skipped", before, before, "Already attempted this prefix.")
            return
        self._attempted.add(attempt)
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
            pass
        if cancel.is_set():
            yield CompactionProgress("cancelled", before, before)
        elif candidate is None:
            yield CompactionProgress(
                "failed",
                before,
                before,
                report.rejected or "Summary unavailable, invalid or over budget.",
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
                self._replacements = {
                    index: message
                    for index, message in self._replacements.items()
                    if index >= candidate.end
                }
                self.tracker.estimate_context(after)
                yield CompactionProgress("completed", before, after, report.completed)
        yield UsageUpdated(self.tracker.snapshot())
