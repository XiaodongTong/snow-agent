"""Protocol-neutral token usage and context-window observability.

Collects the ``usage`` payloads OpenAI / Anthropic streams report, merges
them into one normalized :class:`TokenUsage` shape, tracks per-turn and
session totals in :class:`SessionUsageTracker` and derives the context
window occupancy the status bar and ``/usage`` display. When a provider
does not report usage the current history is estimated conservatively
(``context_source="estimated"``); nothing here ever interrupts a turn.

The context window resolves from ``models.yaml`` first and falls back to
the already-downloaded local ``provider-catalog.json`` cache — strictly
offline, no HTTP request ever.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .agent_images import ImagePart
from .model_messages import NeutralMessage, NeutralPart
from .model_messages import TokenUsage as TokenUsage

__all__ = [
    "MESSAGE_OVERHEAD_TOKENS",
    "ContextUsageSnapshot",
    "SessionUsageTracker",
    "TokenUsage",
    "add_usage",
    "attach_requested_usage",
    "empty_usage_dict",
    "estimate_history_tokens",
    "estimate_text_tokens",
    "extract_anthropic_usage",
    "extract_openai_responses_usage",
    "extract_openai_usage",
    "format_run_usage_line",
    "format_status_usage",
    "requested_usage",
    "resolve_context_window",
    "resolve_context_windows",
    "usage_to_dict",
]


@dataclass(frozen=True)
class ContextUsageSnapshot:
    """Context window occupancy and usage totals at one point in time."""

    last_request: TokenUsage | None
    turn_usage: TokenUsage
    session_usage: TokenUsage
    turn_requests: int
    session_requests: int
    session_turns: int
    context_tokens: int | None
    context_window: int | None
    context_ratio: float | None
    context_source: str  # "provider" | "estimated" | "unknown"
    summary_requests: int = 0
    summary_usage: TokenUsage = TokenUsage()


def _clean_int(value: Any) -> int | None:
    """A non-negative plain int, or ``None`` (statistics never break a turn)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


def _attr_or_key(holder: Any, name: str) -> Any:
    """Read ``name`` from an SDK object or a plain mapping."""
    if holder is None:
        return None
    if isinstance(holder, Mapping):
        return holder.get(name)
    return getattr(holder, name, None)


def _total_of(input_tokens: int | None, output_tokens: int | None) -> int | None:
    if input_tokens is None or output_tokens is None:
        return None
    return input_tokens + output_tokens


def extract_openai_usage(raw: Any) -> TokenUsage | None:
    """Normalize one OpenAI Chat Completions ``usage`` payload.

    ``prompt_tokens`` already includes cached reads and ``completion_tokens``
    already includes reasoning tokens; the detail objects and the
    DeepSeek-style top-level fields carry those breakdowns.
    """
    if raw is None:
        return None
    prompt = _clean_int(_attr_or_key(raw, "prompt_tokens"))
    completion = _clean_int(_attr_or_key(raw, "completion_tokens"))
    total = _clean_int(_attr_or_key(raw, "total_tokens"))
    if prompt is None and completion is None:
        return None
    prompt_details = _attr_or_key(raw, "prompt_tokens_details")
    cached = _clean_int(_attr_or_key(prompt_details, "cached_tokens"))
    if cached is None:
        cached = _clean_int(_attr_or_key(raw, "prompt_cache_hit_tokens"))
    cache_create = _clean_int(_attr_or_key(raw, "cache_creation_input_tokens"))
    completion_details = _attr_or_key(raw, "completion_tokens_details")
    reasoning = _clean_int(_attr_or_key(completion_details, "reasoning_tokens"))
    if reasoning is None:
        reasoning = _clean_int(_attr_or_key(raw, "reasoning_tokens"))
    if total is None:
        total = _total_of(prompt, completion)
    return TokenUsage(
        input_tokens=prompt,
        output_tokens=completion,
        total_tokens=total,
        cached_input_tokens=cached,
        cache_creation_input_tokens=cache_create,
        reasoning_tokens=reasoning,
        provider_reported=True,
    )


def extract_openai_responses_usage(raw: Any) -> TokenUsage | None:
    """Normalize one OpenAI Responses ``usage`` payload.

    ``input_tokens`` already includes cached reads and ``output_tokens``
    already includes reasoning tokens; the detail objects carry those
    breakdowns.
    """
    if raw is None:
        return None
    prompt = _clean_int(_attr_or_key(raw, "input_tokens"))
    completion = _clean_int(_attr_or_key(raw, "output_tokens"))
    if prompt is None and completion is None:
        return None
    cached = _clean_int(
        _attr_or_key(_attr_or_key(raw, "input_tokens_details"), "cached_tokens")
    )
    reasoning = _clean_int(
        _attr_or_key(_attr_or_key(raw, "output_tokens_details"), "reasoning_tokens")
    )
    total = _clean_int(_attr_or_key(raw, "total_tokens"))
    if total is None:
        total = _total_of(prompt, completion)
    return TokenUsage(
        input_tokens=prompt,
        output_tokens=completion,
        total_tokens=total,
        cached_input_tokens=cached,
        reasoning_tokens=reasoning,
        provider_reported=True,
    )


def _anthropic_input_fields(*sources: Any) -> tuple[int | None, int | None, int | None]:
    """The first non-None ``input`` / ``cache_read`` / ``cache_create`` value."""
    base = read = create = None
    for source in sources:
        if base is None:
            base = _clean_int(_attr_or_key(source, "input_tokens"))
        if read is None:
            read = _clean_int(_attr_or_key(source, "cache_read_input_tokens"))
        if create is None:
            create = _clean_int(_attr_or_key(source, "cache_creation_input_tokens"))
    return base, read, create


def extract_anthropic_usage(
    start_usage: Any, delta_usage: Any, snapshot_usage: Any = None
) -> TokenUsage | None:
    """Merge ``message_start`` and ``message_delta`` usage into one shape.

    Anthropic's ``input_tokens`` excludes cache traffic, so the normalized
    input adds ``cache_read_input_tokens`` and
    ``cache_creation_input_tokens``; the final ``output_tokens`` comes from
    ``message_delta`` (or the accumulated snapshot).
    """
    if start_usage is None and delta_usage is None and snapshot_usage is None:
        return None
    base, read, create = _anthropic_input_fields(
        snapshot_usage, start_usage, delta_usage
    )
    output = _clean_int(_attr_or_key(delta_usage, "output_tokens"))
    if output is None:
        output = _clean_int(_attr_or_key(snapshot_usage, "output_tokens"))
    if output is None:
        output = _clean_int(_attr_or_key(start_usage, "output_tokens"))
    reasoning = None
    for source in (delta_usage, snapshot_usage, start_usage):
        details = _attr_or_key(source, "output_tokens_details")
        reasoning = _clean_int(_attr_or_key(details, "thinking_tokens"))
        if reasoning is not None:
            break
    if base is None and read is None and create is None and output is None and reasoning is None:
        return None
    if base is not None or read is not None or create is not None:
        input_tokens = (base or 0) + (read or 0) + (create or 0)
    else:
        input_tokens = None
    return TokenUsage(
        input_tokens=input_tokens,
        output_tokens=output,
        total_tokens=_total_of(input_tokens, output),
        cached_input_tokens=read,
        cache_creation_input_tokens=create,
        reasoning_tokens=reasoning,
        provider_reported=True,
    )


def add_usage(base: TokenUsage, other: TokenUsage | None) -> TokenUsage:
    """Accumulate ``other`` into ``base``; ``None`` fields pass through."""
    if other is None or not other.provider_reported:
        return base

    def _sum(left: int | None, right: int | None) -> int | None:
        if left is None and right is None:
            return None
        return (left or 0) + (right or 0)

    total = _sum(base.total_tokens, other.total_tokens)
    if total is None:
        total = _total_of(
            _sum(base.input_tokens, other.input_tokens),
            _sum(base.output_tokens, other.output_tokens),
        )
    return TokenUsage(
        input_tokens=_sum(base.input_tokens, other.input_tokens),
        output_tokens=_sum(base.output_tokens, other.output_tokens),
        total_tokens=total,
        cached_input_tokens=_sum(base.cached_input_tokens, other.cached_input_tokens),
        cache_creation_input_tokens=_sum(
            base.cache_creation_input_tokens, other.cache_creation_input_tokens
        ),
        reasoning_tokens=_sum(base.reasoning_tokens, other.reasoning_tokens),
        provider_reported=base.provider_reported or other.provider_reported,
    )


# ---- context estimation ------------------------------------------------------


MESSAGE_OVERHEAD_TOKENS = 4


def estimate_text_tokens(text: str) -> int:
    """A conservative token estimate for mixed ASCII / CJK text."""
    if not text:
        return 0
    ascii_chars = len(text) if text.isascii() else len(text.encode("ascii", errors="ignore"))
    non_ascii = len(text) - ascii_chars
    return int(ascii_chars / 4) + int(non_ascii / 1.5) + 1


def _part_tokens(part: NeutralPart) -> int:
    if isinstance(part, ImagePart):
        return part.estimated_tokens
    if isinstance(part, str):  # defensive; parts are dataclass objects
        return estimate_text_tokens(part)
    for attr in ("text", "thinking", "data", "raw_args", "content"):
        value = getattr(part, attr, None)
        if isinstance(value, str):
            return estimate_text_tokens(value)
    return 0


def estimate_history_tokens(history: Sequence[NeutralMessage | Mapping[str, Any]]) -> int:
    """Estimate the token footprint of a neutral history (>= 0).

    Per-message overhead (4 tokens) matches common tokenizer practice;
    thinking and opaque parts count too because some protocols replay them.
    """
    total = 0
    for item in history:
        message = item if isinstance(item, NeutralMessage) else None
        if message is None:
            from .model_messages import normalize_neutral_message

            normalized = normalize_neutral_message(item)
        else:
            normalized = [message]
        for message in normalized:
            total += MESSAGE_OVERHEAD_TOKENS + sum(_part_tokens(part) for part in message.parts)
    return total


def usage_from_history(history: Sequence[NeutralMessage | Mapping[str, Any]]) -> TokenUsage:
    """A non-reported usage shaped purely from the history estimate."""
    return TokenUsage(input_tokens=estimate_history_tokens(history))


# ---- context window resolution ------------------------------------------------


def _catalog_cache_document(cache_path: Path) -> Mapping[str, Any] | None:
    """The locally cached catalog document, or ``None`` (never any HTTP)."""
    try:
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    document = payload.get("catalog")
    return document if isinstance(document, Mapping) else None


def resolve_context_window(entry: Any) -> tuple[int | None, str]:
    """The model's context window and where it came from.

    Order: the ``context_window`` field of the ``models.yaml`` entry
    (``"config"``), the local ``provider-catalog.json`` cache matched by
    provider id or base URL (``"catalog_cache"``), otherwise unknown. The
    cache is read-only and offline; a missing or broken file degrades
    silently.
    """
    return resolve_context_windows((entry,))[0]


def resolve_context_windows(entries: Sequence[Any]) -> list[tuple[int | None, str]]:
    """Resolve one set of model entries against a single offline catalog read."""
    results: list[tuple[int | None, str]] = []
    for entry in entries:
        window = _clean_int(getattr(entry, "context_window", None))
        results.append((window, "config") if window else (None, "unknown"))
    if all(window is not None for window, _ in results):
        return results
    try:
        from .provider_catalog import ProviderCatalog, catalog_cache_path

        document = _catalog_cache_document(catalog_cache_path())
        if document is None:
            return results
        catalog = ProviderCatalog(document)
    except Exception:  # noqa: BLE001 - a broken cache must never break a session
        return results

    provider_windows: dict[tuple[str | None, str | None], dict[str, int]] = {}
    for index, entry in enumerate(entries):
        if results[index][0] is not None:
            continue
        key = getattr(entry, "provider", None), getattr(entry, "base_url", None)
        try:
            if key not in provider_windows:
                match = catalog.match_endpoint(*key)
                models = catalog.models_for(match.provider.id) if match else ()
                provider_windows[key] = {
                    model.id: model.context_length for model in models if model.context_length
                }
            window = provider_windows[key].get(getattr(entry, "model", None))
        except Exception:  # noqa: BLE001 - bad catalog metadata is local to one entry
            continue
        if window is not None:
            results[index] = window, "catalog_cache"
    return results


# ---- session tracking ---------------------------------------------------------


class SessionUsageTracker:
    """Per-session token accounting with context occupancy tracking.

    ``begin_turn`` snapshots the context state so a failed or cancelled turn
    can restore it (real spend stays — billing already happened) while the
    occupancy follows the rolled-back history.
    """

    def __init__(
        self,
        *,
        context_window: int | None = None,
        context_window_source: str = "unknown",
    ) -> None:
        self._empty = TokenUsage()
        self.last_request: TokenUsage | None = None
        self.turn_usage = self._empty
        self.session_usage = self._empty
        self.turn_requests = 0
        self.session_requests = 0
        self.summary_requests = 0
        self.summary_usage = self._empty
        self.session_turns = 0
        self.context_tokens: int | None = None
        self.context_source = "unknown"
        self.context_window = context_window
        self.context_window_source = context_window_source
        self._pre_turn_context: tuple[int | None, str] | None = None

    def configure_context_window(self, window: int | None, source: str) -> None:
        self.context_window = window
        self.context_window_source = source

    def begin_turn(self) -> None:
        self._pre_turn_context = (self.context_tokens, self.context_source)
        self.turn_usage = self._empty
        self.turn_requests = 0

    def record_request(self, usage: TokenUsage | None) -> None:
        """One sub-request finished; accumulate and remember its usage."""
        self.last_request = usage
        self.turn_requests += 1
        self.session_requests += 1
        self.turn_usage = add_usage(self.turn_usage, usage)
        self.session_usage = add_usage(self.session_usage, usage)

    def record_summary_request(self, *, manual: bool) -> None:
        self.summary_requests += 1
        self.session_requests += 1
        if not manual:
            self.turn_requests += 1

    def add_summary_usage(self, usage: TokenUsage | None, *, manual: bool) -> None:
        self.summary_usage = add_usage(self.summary_usage, usage)
        self.session_usage = add_usage(self.session_usage, usage)
        if not manual:
            self.turn_usage = add_usage(self.turn_usage, usage)

    def estimate_context(self, tokens: int) -> None:
        self.context_tokens = tokens
        self.context_source = "estimated"

    def update_context(
        self, history: Sequence[NeutralMessage | Mapping[str, Any]], *, estimate: int | None = None
    ) -> None:
        """Recompute the context occupancy from the last request or estimate."""
        usage = self.last_request
        if usage is not None and usage.input_tokens is not None:
            self.context_tokens = usage.input_tokens + (usage.output_tokens or 0)
            self.context_source = "provider"
            return
        if self.session_requests > 0:
            self.estimate_context(
                estimate if estimate is not None else estimate_history_tokens(history)
            )
            return
        self.context_tokens = 0
        self.context_source = "unknown"

    def rollback_turn(self) -> None:
        """Restore the pre-turn context state; totals stay (real spend)."""
        if self._pre_turn_context is not None:
            self.context_tokens, self.context_source = self._pre_turn_context
        self.turn_usage = self._empty
        self.turn_requests = 0

    def finish_turn(self) -> ContextUsageSnapshot:
        """The turn ended; keep its totals visible until the next ``begin_turn``."""
        self.session_turns += 1
        return self.snapshot()

    def snapshot(self) -> ContextUsageSnapshot:
        ratio = None
        if (
            self.context_tokens is not None
            and self.context_window
            and self.context_window > 0
        ):
            ratio = self.context_tokens / self.context_window
        return ContextUsageSnapshot(
            last_request=self.last_request,
            turn_usage=self.turn_usage,
            session_usage=self.session_usage,
            turn_requests=self.turn_requests,
            session_requests=self.session_requests,
            summary_requests=self.summary_requests,
            summary_usage=self.summary_usage,
            session_turns=self.session_turns,
            context_tokens=self.context_tokens,
            context_window=self.context_window,
            context_ratio=ratio,
            context_source=self.context_source,
        )


# ---- usage dict (agent run JSON / job action result) ---------------------------


#: The canonical all-unknown snapshot for callers of sessions predating
#: usage tracking (or fakes without a ``usage`` on the terminal event).
_EMPTY_SNAPSHOT = ContextUsageSnapshot(
    last_request=None,
    turn_usage=TokenUsage(),
    session_usage=TokenUsage(),
    turn_requests=0,
    session_requests=0,
    session_turns=0,
    context_tokens=None,
    context_window=None,
    context_ratio=None,
    context_source="unknown",
)


def empty_usage_dict() -> dict[str, Any]:
    """The canonical no-usage ``usage`` object (all fields unknown)."""
    return usage_to_dict(_EMPTY_SNAPSHOT)


def requested_usage(snapshot: ContextUsageSnapshot | None) -> dict[str, Any] | None:
    """Usage for an error envelope after at least one tracked request.

    An empty tracker is omitted. Callers must not substitute zeros for that
    absence. Summary requests count: they increment ``session_requests``.
    """
    if snapshot is None or not getattr(snapshot, "session_requests", 0):
        return None
    return usage_to_dict(snapshot)


def attach_requested_usage(details: dict[str, Any], snapshot: ContextUsageSnapshot | None) -> None:
    """Put :func:`requested_usage` on an error ``details`` mapping when present."""
    usage = requested_usage(snapshot)
    if usage is not None:
        details["usage"] = usage


def usage_to_dict(snapshot: ContextUsageSnapshot) -> dict[str, Any]:
    """The structured ``usage`` object of an ``agent run`` result."""
    session = snapshot.session_usage
    total = session.total_tokens
    if total is None:
        total = _total_of(session.input_tokens, session.output_tokens)
    percent = None
    if (
        snapshot.context_ratio is not None
        and snapshot.context_window
        and snapshot.context_window > 0
    ):
        percent = round(snapshot.context_ratio * 100, 2)
    return {
        "input_tokens": session.input_tokens,
        "output_tokens": session.output_tokens,
        "total_tokens": total,
        "cached_input_tokens": session.cached_input_tokens,
        "cache_creation_input_tokens": session.cache_creation_input_tokens,
        "reasoning_tokens": session.reasoning_tokens,
        "requests": snapshot.session_requests,
        "summary": {"requests": snapshot.summary_requests, **asdict(snapshot.summary_usage)},
        "provider_reported": session.provider_reported,
        "context_tokens": snapshot.context_tokens,
        "context_window": snapshot.context_window,
        "context_percent": percent,
        "context_source": snapshot.context_source,
    }


# ---- display formatting --------------------------------------------------------


def _compact_count(value: int | None) -> str | None:
    """``12500`` -> ``12.5k``, ``4200`` -> ``4.2k``, ``1300000`` -> ``1.3M``."""
    if value is None:
        return None
    if value >= 1_000_000:
        number = value / 1_000_000
        return f"{number:.1f}M".replace(".0M", "M")
    if value >= 1_000:
        number = value / 1_000
        return f"{number:.1f}k".replace(".0k", "k")
    return str(value)


def _comma_count(value: int | None) -> str | None:
    return f"{value:,}" if value is not None else None


def format_status_usage(snapshot: ContextUsageSnapshot) -> tuple[str | None, str | None]:
    """Compact ``used/window`` context occupancy and cumulative token count for the status bar.

    The occupancy is ``None`` only before any request measured the context.
    An unknown window shows ``?`` in its place, so the badge never disappears.
    """
    if snapshot.session_requests == 0:
        return None, None
    shown = None
    if snapshot.context_tokens is not None:
        prefix = "~" if snapshot.context_source == "estimated" else ""
        window = _compact_count(snapshot.context_window) if snapshot.context_window else "?"
        shown = f"{prefix}{_compact_count(snapshot.context_tokens)}/{window}"
    session = snapshot.session_usage
    total = session.total_tokens
    if total is None:
        total = _total_of(session.input_tokens, session.output_tokens)
    return shown, _compact_count(total)


def format_run_usage_line(usage: Mapping[str, Any]) -> str | None:
    """The one-line ``agent run`` summary, or ``None`` when nothing to show."""
    if not usage.get("provider_reported"):
        return None
    pieces = []
    for label, key in (("in", "input_tokens"), ("out", "output_tokens")):
        value = _comma_count(usage.get(key))
        if value is not None:
            pieces.append(f"{label} {value}")
    total = _comma_count(usage.get("total_tokens"))
    if total is not None:
        pieces.append(f"total {total}")
    cached = _comma_count(usage.get("cached_input_tokens"))
    if cached:
        pieces.append(f"cached {cached}")
    reasoning = _comma_count(usage.get("reasoning_tokens"))
    if reasoning:
        pieces.append(f"reasoning {reasoning}")
    window = usage.get("context_window")
    if window and usage.get("context_percent") is not None:
        pieces.append(
            f"ctx {usage['context_percent']}%"
            f" ({_compact_count(usage.get('context_tokens'))}/{_compact_count(window)})"
        )
    return "usage: " + " · ".join(pieces) if pieces else None
