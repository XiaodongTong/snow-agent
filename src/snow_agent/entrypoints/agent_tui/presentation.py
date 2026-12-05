"""Rich text styles shared by the inline controls and transcript."""

from __future__ import annotations

from collections.abc import Iterable

from rich.cells import cell_len
from rich.text import Text

from .palette import SNOW_COLORS

SEPARATOR = " · "


def heading(value: str) -> Text:
    return Text(value, style=f"bold {SNOW_COLORS['accent']}")


def muted(value: str) -> Text:
    return Text(value, style=SNOW_COLORS["note"])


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
    title: Text, details: tuple[tuple[str, int], ...], width: int, *, title_minimum: int = 7
) -> Text:
    """Fit a title with fixed-width metadata columns, dropping the trailing columns first."""
    result = title.copy()
    remaining = width - title_minimum
    visible = []
    for value, size in details:
        remaining -= size + 2
        if remaining < 0:
            break
        visible.append((value, size))
    title_width = width - sum(size + 2 for _, size in visible)
    result.truncate(max(0, title_width), overflow="ellipsis", pad=bool(visible))
    for value, size in visible:
        column = muted(value)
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
