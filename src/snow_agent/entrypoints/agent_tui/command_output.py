"""Structured read-only command results for the inline transcript."""

from __future__ import annotations

from typing import Any

from rich.text import Text

from ...core.agent_usage import ContextUsageSnapshot, TokenUsage
from .presentation import SEPARATOR, context_meter, detail_rows, muted


def format_usage_detail(
    *,
    model_id: str,
    provider: str,
    protocol: str,
    snapshot: ContextUsageSnapshot,
    window_source: str,
) -> list[Text]:
    sources = {"config": "Configuration", "catalog_cache": "Catalog cache"}
    window = snapshot.context_window
    source = sources.get(window_source, "Unknown source")
    window_detail = f"{window:,}{SEPARATOR}{source}" if window else "Unknown"
    tokens = snapshot.context_tokens
    ratio = snapshot.context_ratio
    context = Text(f"{tokens:,} tokens" if tokens is not None else "No request yet")
    if window:
        context.append(SEPARATOR)
        context.append_text(context_meter(ratio or 0, 12))
        if ratio is not None:
            context.append(f" {ratio:.1%}")
    if tokens is not None:
        context.append_text(muted(f"{SEPARATOR}{snapshot.context_source.capitalize()}"))
    last = _usage_counts(snapshot.last_request)
    if snapshot.turn_requests:
        last.append_text(muted(f"{SEPARATOR}{snapshot.turn_requests} this turn"))
    session = _usage_counts(snapshot.session_usage)
    request_count = snapshot.session_requests
    turn_count = snapshot.session_turns
    turns = f"{turn_count} {'turn' if turn_count == 1 else 'turns'}"
    requests = f"{request_count} {'request' if request_count == 1 else 'requests'}"
    session.append_text(muted(f"{SEPARATOR}{turns}{SEPARATOR}{requests}"))
    rows = detail_rows(
        [
            ("Model", model_id),
            ("Provider", provider),
            ("Protocol", protocol),
            ("Context window", window_detail),
            ("Context", context),
            ("Last request", last),
            ("Session total", session),
        ]
    )
    if snapshot.session_requests > 0 and not snapshot.session_usage.provider_reported:
        rows.append(muted("The provider did not report streaming usage. Context is estimated."))
    return rows


def _usage_counts(usage: TokenUsage | None) -> Text:
    if usage is None:
        return muted("No usage reported")
    parts = []
    for label, value in (
        ("in", usage.input_tokens),
        ("out", usage.output_tokens),
        ("cached", usage.cached_input_tokens),
        ("cache-created", usage.cache_creation_input_tokens),
        ("reasoning", usage.reasoning_tokens),
        ("total", usage.total_tokens),
    ):
        if value is not None:
            part = Text(f"{value:,} ")
            part.append_text(muted(label))
            parts.append(part)
    return muted(SEPARATOR).join(parts) if parts else muted("No usage reported")


def format_skills_listing(catalog: Any) -> list[Text]:
    rows = []
    for entry in catalog.entries:
        detail = muted(entry.source)
        if entry.description:
            detail.append(SEPARATOR + entry.description)
        rows.append((entry.name, detail))
    lines = detail_rows(rows, key_style="bold") if rows else [muted("No skills available.")]
    if catalog.skipped:
        lines.append(muted(f"Skipped {len(catalog.skipped)} unreadable skill directories."))
    if rows:
        lines.append(muted("Use /skills NAME to run a skill."))
    return lines


def _one_line(text: str) -> str:
    first, *rest = text.splitlines() or [""]
    return first[:60] + "…" if rest or len(first) > 60 else first


def format_queue_preview(
    *,
    steering: list[str] | None,
    items: tuple[Any, ...],
    steers: int,
    steer_style: Any,
    secondary: Any,
) -> Text | None:
    """Format the pending steer / queue / goal-steering preview lines."""
    if steering is not None:
        content = Text()
        for index, line in enumerate(steering):
            if index:
                content.append("\n")
            content.append(line, style=steer_style)
        return content
    if not items:
        return None
    content = Text()
    for index, item in enumerate(items[:3]):
        if index:
            content.append("\n")
        if index < steers:
            content.append(f"steer [{index + 1}] ", style=steer_style)
        else:
            content.append(f"queue [{index - steers + 1}] ", style=secondary)
        content.append(_one_line(item.text))
    if len(items) > 3:
        content.append(f"\n  … +{len(items) - 3} more")
    return content
