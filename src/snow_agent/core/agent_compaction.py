"""One turn's provisional model view. Original offsets never include the primer."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Sequence

from .agent_context import (
    TARGET_PERCENT,
    PreparedRequest,
    message_tokens,
    prepare_request,
    reply_reserve,
)
from .agent_events import CompactionProgress, UsageUpdated
from .agent_evidence import EvidencePolicy
from .agent_summary import Checkpoint, is_instruction, summarize
from .agent_usage import SessionUsageTracker, estimate_text_tokens
from .model_messages import NeutralMessage

MIN_SAVING = 64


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
    best = None
    for i in range(start, stop):
        if not is_instruction(messages[i]):
            saving += message_tokens(messages[i])
        if i + 1 not in cuts or messages[i].role == "user" or saving < MIN_SAVING:
            continue
        best = i + 1
        if budget.input_tokens - saving - old_size + min(512, target // 4) <= target:
            break
    return best


class Compactor:
    def __init__(
        self, checkpoint: Checkpoint | None, tracker: SessionUsageTracker, private_names=()
    ):
        self.private_names = private_names
        self.current = checkpoint
        self.tracker = tracker
        self._attempted: set[tuple[int, int]] = set()

    def policy(self, key: str) -> EvidencePolicy:
        return EvidencePolicy(key, self.private_names)

    def prepare(self, history, primer_count, tools, checkpoint: Checkpoint | None = None):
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
        forced: bool = False,
        manual: bool = False,
        save: Callable[[Checkpoint], None] | None = None,
    ) -> AsyncIterator[CompactionProgress | UsageUpdated]:
        self.request = self.prepare(history, primer_count, tools)
        budget = self.request.budget
        before = budget.input_tokens
        if not (manual or forced) and (
            budget.input_budget is None
            or max(before, self.tracker.context_tokens or 0) < budget.input_budget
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
        try:
            candidate = await summarize(
                adapter,
                self.policy(key() if callable(key) else key),
                thinking,
                self.tracker,
                cancel,
                messages,
                self.request.cut_points,
                self.current,
                end,
                manual=manual,
            )
        except Exception:
            # Optional model failures, including limits, never become a pending task.
            pass
        if cancel.is_set():
            yield CompactionProgress("cancelled", before, before)
        elif candidate is None:
            yield CompactionProgress(
                "failed", before, before, "Summary unavailable, invalid or over budget."
            )
        else:
            smaller = self.prepare(history, primer_count, self.request.tools, candidate)
            after = smaller.budget.input_tokens
            if before - after < MIN_SAVING:
                yield CompactionProgress("skipped", before, before, "Insufficient savings.")
            else:
                if save is not None:
                    save(candidate)
                self.current, self.request = candidate, smaller
                self.tracker.estimate_context(after)
                yield CompactionProgress("completed", before, after)
        yield UsageUpdated(self.tracker.snapshot())
