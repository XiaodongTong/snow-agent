"""Rich text styles shared by the inline controls and transcript."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from rich.cells import cell_len
from rich.text import Text

from .palette import SNOW_COLORS

SEPARATOR = " · "
STEERING_PREFIX = "steering...："


def activity_label(streaming_thinking: bool) -> str:
    return "thinking…" if streaming_thinking else "running…"


def heading(value: str) -> Text:
    return Text(value, style=f"bold {SNOW_COLORS['accent']}")


def muted(value: str) -> Text:
    return Text(value, style=SNOW_COLORS["note"])


def model_name(entry: Any) -> str:
    """The model's own name: its id without the provider namespace."""
    return entry.id.rsplit("/", 1)[-1]


def intensity_label(thinking: Any) -> str:
    """The thinking intensity in use; empty for a model without reasoning options."""
    return thinking.label.removeprefix("thinking: ") if thinking is not None else ""


def model_label(entry: Any, thinking: Any) -> str:
    """``<model> · <intensity>`` as the banner shows it.

    The provider namespace and display name stay out of it; a model without
    reasoning options is named alone.
    """
    name, intensity = model_name(entry), intensity_label(thinking)
    return f"{name}{SEPARATOR}{intensity}" if intensity else name


def worktree_branch_label(branch: str, worktree: Any) -> str:
    """Combine a managed worktree marker with the active branch for the banner."""
    if worktree is not None and getattr(worktree, "managed", False):
        effective = branch or str(getattr(worktree, "branch", "") or "")
        tag = f"wt:{worktree.name}"
        return f"{tag}{SEPARATOR}{effective}" if effective else tag
    return branch


def detail_rows(
    items: Iterable[tuple[str, str | Text]], *, key_style: str = SNOW_COLORS["note"]
) -> list[Text]:
    """Align keys and preserve any emphasis within the values."""
    items = list(items)
    key_width = max((cell_len(key) for key, _ in items), default=0)
    rows = []
    for key, value in items:
        row = Text().append(key, style=key_style)
        row.pad_right(key_width - row.cell_len + 2)
        row.append_text(value if isinstance(value, Text) else Text(value))
        rows.append(row)
    return rows


def fitted_row(
    title: Text,
    details: tuple[tuple[str | Text, int], ...],
    width: int,
    *,
    title_minimum: int = 7,
    title_suffix: Text | None = None,
    keep_details: bool = False,
) -> Text:
    """Fit a title with fixed-width metadata columns.

    Trailing columns are dropped first when space is tight. With
    ``keep_details`` every column is kept and the title gives up its minimum
    instead; columns are still dropped when they cannot fit even on their own.
    """
    result = title.copy()
    visible = []
    if keep_details and sum(size + 2 for _, size in details) <= width:
        visible = list(details)
    else:
        remaining = width - title_minimum
        for value, size in details:
            remaining -= size + 2
            if remaining < 0:
                break
            visible.append((value, size))
    title_width = width - sum(size + 2 for _, size in visible)
    if title_width <= 0:
        result.truncate(0, overflow="crop", pad=False)
    else:
        if title_suffix:
            result.truncate(max(0, title_width - title_suffix.cell_len), overflow="ellipsis")
            result.append_text(title_suffix)
        result.truncate(title_width, overflow="ellipsis", pad=bool(visible))
    for value, size in visible:
        column = value.copy() if isinstance(value, Text) else muted(value)
        column.truncate(size, overflow="ellipsis", pad=True)
        result.append("  ")
        result.append_text(column)
    result.rstrip()
    return result


def context_style(ratio: float) -> str:
    return SNOW_COLORS["error" if ratio >= 0.95 else "warning" if ratio >= 0.80 else "secondary"]


def context_meter(ratio: float, slots: int) -> Text:
    fill = min(slots, max(0, round(ratio * slots)))
    bar = Text("▰" * fill, style=context_style(ratio))
    bar.append("▱" * (slots - fill), style=SNOW_COLORS["divider"])
    return bar
