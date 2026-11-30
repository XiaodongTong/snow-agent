"""Working-set assembly for one model call.

The session transcript stays verbatim. Each model call gets a fresh
working set: the primer, the current turn (tool calls kept with their
results), earlier turns that literally match the current user text, then
as much of the recent tail as fits. A turn that does not fit is left out
of this call only. Nothing here summarizes, calls a model, or writes the
working set back onto the transcript.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace

from .agent_usage import estimate_history_tokens
from .model_messages import (
    NeutralMessage,
    NeutralPart,
    OpaqueReasoningPart,
    RedactedThinkingPart,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolResultPart,
    normalize_neutral_message,
)

__all__ = [
    "WorkingContext",
    "assemble_working_context",
    "assembly_input_budget",
]

#: Reply headroom withheld from a known context window (tokens).
_OUTPUT_RESERVE_CAP = 4096
#: Share of the input budget held for literal recall of earlier turns.
#: Unused reserve is given back to the recent tail.
_RECALL_BUDGET_RATIO = 0.25

_STOPWORDS = frozenset(
    """
    a an the and or but if then else what which who whom whose when where why
    how is are was were be been being do does did of to for in on at from with
    by as this that these those it its into about not no yes
    """.split()
)
_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{2,}")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_STRING_ATTRS = ("text", "content", "raw_args", "thinking", "data")


@dataclass(frozen=True)
class WorkingContext:
    """Messages for one model call, assembled from a full transcript.

    ``omitted_count`` is how many stored messages were left out of this
    call. Those messages stay in the transcript unchanged.
    """

    messages: tuple[NeutralMessage, ...]
    omitted_count: int
    estimated_tokens: int
    budget_tokens: int | None


def assembly_input_budget(context_window: int | None) -> int | None:
    """Input-token budget for one call, or ``None`` when the window is unknown.

    A known window keeps a reply reserve (one eighth of the window, capped).
    An unknown window means the call carries the full transcript: there is
    no limit to fit, and nothing is dropped.
    """
    if not isinstance(context_window, int) or isinstance(context_window, bool):
        return None
    if context_window <= 0:
        return None
    reserve = min(_OUTPUT_RESERVE_CAP, max(context_window // 8, 1))
    return max(context_window - reserve, 1)


def assemble_working_context(
    history: Sequence[NeutralMessage],
    *,
    budget_tokens: int | None,
    primer_count: int = 0,
) -> WorkingContext:
    """Assemble one call's messages from ``history`` without modifying it.

    ``budget_tokens is None`` (or a budget the transcript already fits)
    returns the same messages in order. Otherwise the call keeps the current
    turn, an open tool exchange, the primer when it fits, recent turns, and
    earlier turns that share terms with the current user text.
    """
    normalized: list[NeutralMessage] = []
    for item in history:
        normalized.extend(normalize_neutral_message(item))
    estimated = estimate_history_tokens(normalized)
    if not normalized or budget_tokens is None or estimated <= budget_tokens:
        return WorkingContext(tuple(normalized), 0, estimated, budget_tokens)

    budget = budget_tokens
    turns = _split_turns(normalized, primer_count)
    primer_index = 0 if primer_count > 0 else None
    last = len(turns) - 1
    selected: set[int] = set()
    chosen: dict[int, list[NeutralMessage]] = {}
    used = 0

    def take(index: int, messages: list[NeutralMessage], cost: int) -> None:
        nonlocal used
        if index in selected:
            return
        selected.add(index)
        chosen[index] = messages
        used += cost

    last_messages = _slice(normalized, turns[last])
    last_cost = estimate_history_tokens(last_messages)
    if last_cost > budget:
        last_messages = _clip_messages(last_messages, budget)
        last_cost = estimate_history_tokens(last_messages)
    take(last, last_messages, last_cost)

    if last > 0 and _user_only(chosen[last]):
        previous = last - 1
        if previous != primer_index and _has_tool(_slice(normalized, turns[previous])):
            _take_tool_turn(normalized, turns, previous, budget, used, take)

    if primer_index is not None and primer_index not in selected:
        _take_if_fits(normalized, turns, primer_index, budget, used, take)

    recall_reserve = max(int(budget * _RECALL_BUDGET_RATIO), 1)
    recent_cap = max(budget - recall_reserve, 1)
    recent_tokens = sum(
        estimate_history_tokens(chosen[index])
        for index in selected
        if index != primer_index
    )
    for index in range(last - 1, -1, -1):
        if index in selected or index == primer_index:
            continue
        messages = _slice(normalized, turns[index])
        cost = estimate_history_tokens(messages)
        if recent_tokens + cost > recent_cap or used + cost > budget:
            break
        take(index, messages, cost)
        recent_tokens += cost

    query = _query_text(normalized, turns, last, primer_index)
    terms = _terms(query)
    ranked: list[tuple[int, int]] = []
    for index in range(len(turns)):
        if index in selected:
            continue
        score = _score(_slice(normalized, turns[index]), terms)
        if score > 0:
            ranked.append((score, index))
    ranked.sort(key=lambda item: (-item[0], -item[1]))
    for _score_value, index in ranked:
        _take_if_fits(normalized, turns, index, budget, used, take)

    for index in range(last - 1, -1, -1):
        if index in selected or index == primer_index:
            continue
        messages = _slice(normalized, turns[index])
        cost = estimate_history_tokens(messages)
        if used + cost > budget:
            break
        take(index, messages, cost)

    emitted: list[NeutralMessage] = []
    included = 0
    for index, bounds in enumerate(turns):
        if index not in selected:
            continue
        emitted.extend(chosen[index])
        included += bounds[1] - bounds[0]
    return WorkingContext(
        tuple(emitted),
        len(normalized) - included,
        estimate_history_tokens(emitted),
        budget,
    )


def _take_tool_turn(
    history: Sequence[NeutralMessage],
    turns: Sequence[tuple[int, int]],
    index: int,
    budget: int,
    used: int,
    take,
) -> None:
    """Keep an open tool exchange, clipping the copy only when it does not fit."""
    messages = _slice(history, turns[index])
    cost = estimate_history_tokens(messages)
    if used + cost <= budget:
        take(index, messages, cost)
        return
    room = budget - used
    if room <= 0:
        return
    fitted = _clip_messages(messages, room)
    fitted_cost = estimate_history_tokens(fitted)
    if fitted_cost <= room:
        take(index, fitted, fitted_cost)


def _take_if_fits(
    history: Sequence[NeutralMessage],
    turns: Sequence[tuple[int, int]],
    index: int,
    budget: int,
    used: int,
    take,
) -> None:
    messages = _slice(history, turns[index])
    cost = estimate_history_tokens(messages)
    if used + cost <= budget:
        take(index, messages, cost)


def _slice(history: Sequence[NeutralMessage], bounds: tuple[int, int]) -> list[NeutralMessage]:
    return list(history[bounds[0] : bounds[1]])


def _split_turns(
    history: Sequence[NeutralMessage], primer_count: int
) -> list[tuple[int, int]]:
    """Half-open ranges. A turn starts at a user message and runs to the next."""
    count = len(history)
    primer = min(max(primer_count, 0), count)
    turns: list[tuple[int, int]] = []
    if primer:
        turns.append((0, primer))
    index = primer
    while index < count:
        if history[index].role != "user":
            end = index + 1
            while end < count and history[end].role != "user":
                end += 1
            turns.append((index, end))
            index = end
            continue
        end = index + 1
        while end < count and history[end].role != "user":
            end += 1
        turns.append((index, end))
        index = end
    if not turns:
        turns.append((0, count))
    return turns


def _user_only(messages: Sequence[NeutralMessage]) -> bool:
    return bool(messages) and all(message.role == "user" for message in messages)


def _has_tool(messages: Sequence[NeutralMessage]) -> bool:
    for message in messages:
        for part in message.parts:
            if isinstance(part, (ToolCallPart, ToolResultPart)):
                return True
    return False


def _query_text(
    history: Sequence[NeutralMessage],
    turns: Sequence[tuple[int, int]],
    last: int,
    primer_index: int | None,
) -> str:
    """User text of the current turn, plus the previous turn when it is in play."""
    chunks = [_user_text(_slice(history, turns[last]))]
    previous = last - 1
    if previous >= 0 and previous != primer_index:
        chunks.append(_user_text(_slice(history, turns[previous])))
    return "\n".join(chunk for chunk in chunks if chunk)


def _user_text(messages: Sequence[NeutralMessage]) -> str:
    parts: list[str] = []
    for message in messages:
        if message.role != "user":
            continue
        for part in message.parts:
            if isinstance(part, TextPart) and part.text:
                parts.append(part.text)
    return "\n".join(parts)


def _terms(text: str) -> set[str]:
    """Literal recall keys: identifiers and CJK bigrams, without single characters."""
    terms = {word.lower() for word in _WORD_RE.findall(text) if word.lower() not in _STOPWORDS}
    for run in _CJK_RUN_RE.findall(text):
        for index in range(len(run) - 1):
            terms.add(run[index : index + 2])
    return terms


def _distinctive(term: str) -> bool:
    """A hit specific enough to pull an earlier turn into this call.

    Three-letter words such as ``run`` are not enough on their own. A CJK
    bigram is, because single characters were never added to the term set.
    """
    if len(term) >= 4:
        return True
    return len(term) == 2 and all("\u4e00" <= char <= "\u9fff" for char in term)


def _score(messages: Sequence[NeutralMessage], terms: set[str]) -> int:
    if not terms:
        return 0
    haystack = _message_blob(messages).lower()
    if not haystack:
        return 0
    matched = [term for term in terms if term in haystack]
    if not any(_distinctive(term) for term in matched):
        return 0
    return len(matched)


def _message_blob(messages: Sequence[NeutralMessage]) -> str:
    chunks: list[str] = []
    for message in messages:
        for part in message.parts:
            payload = _payload(part)
            if payload:
                chunks.append(payload[1])
    return "\n".join(chunks)


def _payload(part: NeutralPart) -> tuple[str, str] | None:
    for attr in _STRING_ATTRS:
        value = getattr(part, attr, None)
        if isinstance(value, str) and value:
            return attr, value
    return None


def _clip_messages(messages: Sequence[NeutralMessage], budget: int) -> list[NeutralMessage]:
    """A copy of ``messages`` shrunk until it fits; the originals stay intact.

    Thinking parts are dropped from the copy first. Tool call and result
    messages stay paired. Payloads are halved until the estimate fits or
    nothing shrinks further.
    """
    clipped = [_without_thinking(message) for message in messages]
    guard = 0
    while estimate_history_tokens(clipped) > budget and guard < 64:
        guard += 1
        shrunk = _shrink_once(clipped)
        if shrunk is None:
            break
        clipped = shrunk
    return clipped


def _without_thinking(message: NeutralMessage) -> NeutralMessage:
    kept = [
        part
        for part in message.parts
        if not isinstance(part, (ThinkingPart, RedactedThinkingPart, OpaqueReasoningPart))
    ]
    if not kept:
        if message.role == "tool":
            kept = [ToolResultPart(call_id="", name="", content="")]
        else:
            kept = [TextPart(text="")]
    if len(kept) == len(message.parts):
        return message
    return NeutralMessage(message.role, tuple(kept))


def _shrink_once(messages: list[NeutralMessage]) -> list[NeutralMessage] | None:
    target: tuple[int, int] | None = None
    longest = 0
    for message_index, message in enumerate(messages):
        for part_index, part in enumerate(message.parts):
            found = _payload(part)
            if found is None:
                continue
            if len(found[1]) > longest:
                longest = len(found[1])
                target = (message_index, part_index)
    if target is None or longest <= 0:
        return None
    message_index, part_index = target
    message = messages[message_index]
    part = message.parts[part_index]
    found = _payload(part)
    if found is None:
        return None
    attr, value = found
    shortened = "" if len(value) <= 1 else value[: max(len(value) // 2, 1)]
    updated = replace(part, **{attr: shortened})
    parts = list(message.parts)
    parts[part_index] = updated
    copied = list(messages)
    copied[message_index] = NeutralMessage(message.role, tuple(parts))
    return copied
