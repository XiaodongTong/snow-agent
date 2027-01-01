"""Live status of running subagents in chat."""

from __future__ import annotations

from collections.abc import Sequence

from rich.cells import cell_len
from rich.text import Text

from ...core.agent_background import SubagentInfo
from .palette import SNOW_COLORS
from .tool_detail import clip_cells, one_line


def _elapsed_clock(ms: int) -> str:
    """Compact ``m:ss`` or ``h:mm:ss`` elapsed display for running commands."""
    total_seconds = max(0, ms // 1000)
    hours, rem = divmod(total_seconds, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02}:{seconds:02}"
    return f"{minutes}:{seconds:02}"


def format_subagent_strip(
    running: Sequence[SubagentInfo],
    *,
    width: int,
    frame_index: int = 0,
    frames: str = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏",
) -> Text | None:
    """Format running background subagents above the composer; ``None`` when empty."""
    if not running:
        return None
    avail = max(20, width - 4)
    out = Text()
    for index, info in enumerate(running):
        if index:
            out.append("\n")
        frame = frames[(frame_index + index) % len(frames)] if frames else "⟳"
        elapsed = _elapsed_clock(info.elapsed_ms())
        tail = f" · {elapsed}"
        prefix = f"{frame} {info.display_id}  "
        raw_label = one_line(info.title) if info.title else info.role
        label_budget = max(8, avail - cell_len(prefix) - cell_len(tail))
        label = clip_cells(raw_label, label_budget)
        out.append(f"{frame} ", style=SNOW_COLORS["accent"])
        out.append(info.display_id, style=f"bold {SNOW_COLORS['tool']}")
        out.append("  ", style="")
        out.append(label, style=SNOW_COLORS["tool"])
        out.append(tail, style=SNOW_COLORS["note"])
    return out
