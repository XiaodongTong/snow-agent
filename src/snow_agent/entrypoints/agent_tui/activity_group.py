"""Grouped live and collapsible activity block for thinking and tool calls.

One contiguous run of thinking segments and model tool calls inside a turn
shares a single top-level :class:`ActivityGroup` block on the live page:

- While only a single thinking segment has arrived (no tool calls yet), the
  block delegates to :class:`ThinkingRow` so pure-thinking turns keep their
  quiet one-line reel.
- Once any tool call joins the run, the block renders a live dynamic header
  (spinner, step count, elapsed time, and latest thinking preview) over a
  bounded sliding window of recent tool rows. The header stays live between
  tool batches too, while the model thinks or its next output is on its way.
- When the run settles (answer text, steer, Plan card, or turn end), it
  keeps the same window and preview, with a static status and elapsed time.
  Only calls outside the window need highlights in the earlier-call summary.
- Pressing ``ctrl+o`` toggles the whole group in place between its compact
  window and the full chronological timeline of thinking traces and tool
  details.

Pure Rich presentation with no Textual dependency and no background fills.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from io import StringIO
from typing import Any

from rich.cells import cell_len
from rich.console import Console
from rich.style import Style
from rich.text import Text

from .markdown_render import page_width, wrap_styled_cells
from .thinking_reel import (
    clip_cells as _reel_clip_cells,
    style_thinking_header,
    summary_line,
    wrap_cells,
)
from .thinking_row import ThinkingRow
from .tool_detail import (
    clip_cells,
    data_dict,
    error_dict,
    one_line,
    plural,
    resolve_diff,
)
from .tool_render import (
    TOOL_HANDOFF_MARK,
    TOOL_RUNNING_MARK,
    format_duration,
    has_negative_outcome,
    is_tool_interrupted,
)

#: Braille spinner frames and cadence matching the chat activity bar.
_SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
_SPINNER_TICK_SECONDS = 0.12

#: Maximum calls shown simultaneously in the compact window.
_VISIBLE_TOOLS = 3

#: Maximum cells for a Bash label in the earlier-call summary.
_BASH_HIGHLIGHT_CELLS = 24

#: Maximum body lines kept per expanded thinking segment inside a group.
_MAX_EXPANDED_THINKING_LINES = 80

#: Canonical category display order for header counts.
_CATEGORY_ORDER: tuple[str, ...] = (
    "search",
    "read",
    "edit",
    "bash",
    "subagent",
    "question",
    "plan",
    "tool",
)

_TOOL_CATEGORIES: dict[str, str] = {
    "Glob": "search",
    "Grep": "search",
    "HistorySearch": "search",
    "WebSearch": "search",
    "Read": "read",
    "HistoryRead": "read",
    "WebFetch": "read",
    "Edit": "edit",
    "Write": "edit",
    "Bash": "bash",
    "Subagent": "subagent",
    "AskUserQuestion": "question",
    "SubmitPlan": "plan",
}

_RAIL = "  │ "
_CTRL_O_HINT = "  (ctrl+o)"


def _parse_ansi_rows(chunk: str) -> list[Text]:
    """Split a rendered ANSI chunk into Rich rows, stripping leading blank separators."""
    raw = chunk.split("\n")
    if raw and raw[-1] == "":
        raw.pop()
    while raw and not raw[0].strip():
        raw.pop(0)
    return [Text.from_ansi(row) if row else Text("") for row in raw]


def _tool_category(name: str) -> str:
    return _TOOL_CATEGORIES.get(name, "tool")


def _category_summary(tools: list[ToolActivityItem]) -> str:
    counts: dict[str, int] = {}
    for item in tools:
        cat = _tool_category(item.name)
        counts[cat] = counts.get(cat, 0) + 1
    parts = [f"{counts[cat]} {cat}" for cat in _CATEGORY_ORDER if counts.get(cat)]
    return " · ".join(parts)


def _short_display_paths(paths: list[str]) -> dict[str, str]:
    """Use basenames where unique; add parent segments only on collisions."""
    unique = list(dict.fromkeys(paths))
    segments = {path: [part for part in path.replace("\\", "/").split("/") if part] for path in unique}
    result: dict[str, str] = {}
    depths = {path: 1 for path in unique}
    while True:
        by_label: dict[str, list[str]] = {}
        for path in unique:
            parts = segments[path]
            label = "/".join(parts[-depths[path] :]) if parts else path
            by_label.setdefault(label, []).append(path)
        progressed = False
        for label, group in by_label.items():
            if len(group) == 1:
                result[group[0]] = label
                continue
            for path in group:
                if depths[path] < len(segments[path]):
                    depths[path] += 1
                    progressed = True
                else:
                    result[path] = path
        if not progressed or len(result) == len(unique):
            for path in unique:
                if path not in result:
                    parts = segments[path]
                    result[path] = "/".join(parts[-depths[path] :]) if parts else path
            return result


@dataclass
class ToolActivityItem:
    """One model tool call tracked inside an :class:`ActivityGroup`."""

    call_id: str
    name: str
    arguments: dict[str, Any] | None
    compact_rows: list[Text]
    expanded_rows: list[Text]
    finished: bool = False
    ok: bool = True
    error_code: str | None = None
    envelope: dict[str, Any] | None = None
    display: dict[str, Any] | None = None
    duration_ms: int | None = None
    cancelled: bool = False

    def rows(self, *, expanded: bool, frame: str | None) -> list[Text]:
        rows = self.expanded_rows if expanded else self.compact_rows
        if not frame or not rows:
            return rows
        # A call in flight turns its running mark; a call that handed its work
        # to the background (a command or subagent still running) turns its
        # handoff mark until the group settles, which the completion does.
        # Keep the cached ANSI styles and never replace markers in arguments or output.
        mark = TOOL_HANDOFF_MARK if self.finished else TOOL_RUNNING_MARK
        head = rows[0]
        if not head.plain.startswith(mark):
            return rows
        head = head.copy()
        head.plain = frame + head.plain[1:]
        return [head, *rows[1:]]


@dataclass
class _HighlightEntry:
    """One result from an earlier call outside the compact window."""

    priority: int  # 0 = warning/interrupted/backgrounded, 1 = edit/failure, 2 = normal bash
    spans: list[tuple[str, str]]

    @property
    def plain(self) -> str:
        return "".join(text for text, _ in self.spans)


class ActivityGroup:
    """Live-updating, collapsible group of thinking segments and tool calls."""

    def __init__(
        self,
        expanded: bool = False,
        *,
        palette: Any = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.expanded = expanded
        self.settled = False
        self.lead = False
        #: Set while final-only keeps the group off the page and out of the
        #: scrollback. The session history still holds it, so ctrl+o shows it
        #: once final-only is off.
        self.concealed = False
        self._palette = palette
        self._clock = clock
        self._started_at = clock()
        self._ended_at: float | None = None
        self._items: list[ThinkingRow | ToolActivityItem] = []
        self._open_thinking: ThinkingRow | None = None
        self._tools_by_id: dict[str, ToolActivityItem] = {}
        self._tool_count = 0
        self._omitted_lines = 0
        self._omitted_lead = False
        # Only the live page is sliced. History and saved turns own the full group.
        self.page_start = 0
        self._last_width = 80

    # ---- state queries ------------------------------------------------------

    @property
    def has_tools(self) -> bool:
        return self._tool_count > 0

    @property
    def tool_count(self) -> int:
        return self._tool_count

    @property
    def expandable(self) -> bool:
        if self.has_tools:
            return True
        return any(isinstance(item, ThinkingRow) and item.expandable for item in self._items)

    @property
    def thinking(self) -> bool:
        return not self.has_tools

    @property
    def _single_thinking(self) -> ThinkingRow | None:
        if not self.has_tools and len(self._items) == 1 and isinstance(self._items[0], ThinkingRow):
            return self._items[0]
        return None

    def owns_call(self, call_id: str) -> bool:
        return bool(call_id and call_id in self._tools_by_id)

    def _tools(self) -> list[ToolActivityItem]:
        return [item for item in self._items if isinstance(item, ToolActivityItem)]

    # ---- mutation API -------------------------------------------------------

    def ensure_open_thinking(self) -> ThinkingRow:
        if self._open_thinking is None:
            row = ThinkingRow(self.expanded, palette=self._palette)
            row.lead = self.lead if not self._items else False
            self._items.append(row)
            self._open_thinking = row
        return self._open_thinking

    def close_thinking(self) -> bool:
        row, self._open_thinking = self._open_thinking, None
        if row is None:
            return False
        row.reel.settle()
        return row.expanded and bool(row.text.strip())

    def drop_open_thinking(self) -> bool:
        """Discard the open incomplete thinking row. Return True when the group is empty."""
        row, self._open_thinking = self._open_thinking, None
        if row is not None and row in self._items:
            self._items.remove(row)
        return not self._items

    def start_tool(
        self, call_id: str, closed: str, opened: str, meta: dict[str, Any]
    ) -> None:
        self.close_thinking()
        item = ToolActivityItem(
            call_id=call_id,
            name=str(meta.get("name", "")),
            arguments=meta.get("arguments") if isinstance(meta.get("arguments"), dict) else None,
            compact_rows=_parse_ansi_rows(closed),
            expanded_rows=_parse_ansi_rows(opened),
            finished=False,
        )
        self._items.append(item)
        if call_id:
            self._tools_by_id[call_id] = item
        self._tool_count += 1

    def finish_tool(
        self, call_id: str, closed: str, opened: str, meta: dict[str, Any]
    ) -> None:
        compact_rows = _parse_ansi_rows(closed)
        expanded_rows = _parse_ansi_rows(opened)
        item = self._tools_by_id.pop(call_id, None) if call_id else None
        if item is None:
            self.close_thinking()
            item = ToolActivityItem(
                call_id=call_id,
                name=str(meta.get("name", "")),
                arguments=meta.get("arguments") if isinstance(meta.get("arguments"), dict) else None,
                compact_rows=compact_rows,
                expanded_rows=expanded_rows,
            )
            self._items.append(item)
            self._tool_count += 1
        else:
            item.compact_rows = compact_rows
            item.expanded_rows = expanded_rows
            if isinstance(meta.get("arguments"), dict):
                item.arguments = meta["arguments"]
        item.finished = True
        item.ok = bool(meta.get("ok", True))
        item.error_code = meta.get("error_code")
        item.envelope = meta.get("envelope") if isinstance(meta.get("envelope"), dict) else None
        item.display = meta.get("display") if isinstance(meta.get("display"), dict) else None
        duration = meta.get("duration_ms")
        item.duration_ms = int(duration) if isinstance(duration, int) and duration >= 0 else None
        item.cancelled = bool(meta.get("cancelled", False))

    def settle(self) -> None:
        if self.settled:
            return
        self.settled = True
        self._ended_at = self._clock()
        self.close_thinking()
        for item in self._items:
            if isinstance(item, ThinkingRow):
                item.reel.settle()

    def needs_clock(self) -> bool:
        if self.settled:
            return False
        if self.has_tools:
            # Between tool batches the model thinks or its next output is on
            # the way: the run goes on, so the header stays live.
            return True
        return self._open_thinking is not None and self._open_thinking.reel.busy()

    def tick(self) -> bool:
        changed = False
        if self._open_thinking is not None and self._open_thinking.reel.tick():
            changed = True
        if not self.settled and self.has_tools:
            changed = True
        return changed

    # ---- TurnTail 5-method block protocol -----------------------------------

    def set_expanded(self, expanded: bool, width: int) -> None:
        self.expanded = expanded
        for item in self._items:
            if isinstance(item, ThinkingRow):
                item.set_expanded(expanded, width)

    def rich_lines(self, width: int) -> list[Text]:
        if self.concealed:
            return []
        return self._page_rows(width)[self.page_start :]

    def release_prefix(self, count: int, width: int) -> str:
        """Scroll off rendered rows without removing any thinking or tool items."""
        rows = self.rich_lines(width)[:count]
        self.page_start += len(rows)
        # The compact sliding window is transient. Only expanded rows belong
        # in scrollback while the group is still running.
        return self._serialize(rows, width) if self.expanded else ""

    def _page_rows(self, width: int) -> list[Text]:
        self._last_width = max(1, width)
        single = self._single_thinking
        if single is not None:
            single.lead = self.lead
            single.reel.expanded = self.expanded
            return single.rich_lines(self._last_width)
        rows = self._render_group_rows(self._last_width, for_page=True)
        if not rows:
            return []
        if self._omitted_lines > 0:
            rows = rows[self._omitted_lines :]
            if not rows:
                return []
        return [Text(""), *rows] if self.lead else rows

    def lines(self, width: int) -> list[str]:
        return [row.plain for row in self.rich_lines(width)]

    def commit(self, width: int) -> str:
        if self.concealed:
            return ""
        target = max(1, width)
        single = self._single_thinking
        if single is not None:
            single.lead = self.lead
            single.reel.expanded = self.expanded
            return single.commit(target)
        rows = self._render_group_rows(target, for_page=False)
        if not rows:
            return ""
        if self._omitted_lines > 0:
            rows = rows[self._omitted_lines :]
            if not rows:
                return ""
        return self._serialize([Text(""), *rows] if self.lead else rows, target)

    def _serialize(self, rows: list[Text], target: int) -> str:
        if self._palette is None:
            return "".join(row.plain + "\n" for row in rows)
        console = Console(
            file=StringIO(),
            width=target,
            height=1,
            force_terminal=True,
            color_system="truecolor",
        )
        for row in rows:
            console.print(row, end="\n", overflow="ignore", crop=False)
        return console.file.getvalue()

    def restore_full(self) -> None:
        """Restore any lines omitted during a resize reflow."""
        self.page_start = 0
        if self._omitted_lead:
            self.lead = True
            self._omitted_lead = False
        self._omitted_lines = 0
        for item in self._items:
            if isinstance(item, ThinkingRow):
                item.restore_full()

    def omit_leading_lines(self, count: int) -> bool:
        if count <= 0:
            return not bool(self.lines(self._last_width))
        single = self._single_thinking
        if single is not None:
            single.lead = self.lead
            empty = single.omit_leading_lines(count)
            self.lead = single.lead
            if single._omitted_lead:
                self._omitted_lead = True
            return empty
        if self.lead and count > 0:
            self.lead = False
            self._omitted_lead = True
            count -= 1
        if count > 0:
            self._omitted_lines += count
        return not bool(self.lines(self._last_width))

    # ---- styling helpers ----------------------------------------------------

    def _style(self, key: str) -> Style | None:
        palette = self._palette
        if palette is None or not key:
            return None
        style = getattr(palette, key, None)
        if style is not None:
            return style
        fallbacks: dict[str, tuple[Style | None, ...]] = {
            "thinking_icon": (palette.thinking, palette.detail),
            "tool_running": (palette.tool, palette.note),
            "tool_ok": (palette.success, palette.tool),
            "tool_error": (palette.error, palette.tool),
            "warning": (palette.note,),
        }
        for candidate in fallbacks.get(key, ()):
            if candidate is not None:
                return candidate
        return None

    def _bold_tool_style(self) -> Style | None:
        base = self._style("tool")
        return base + Style(bold=True) if base is not None else None

    def _dim_detail_style(self) -> Style | None:
        base = self._style("detail")
        return (base + Style(dim=True)) if base is not None else None

    def _rail_style(self) -> Style | None:
        return self._style("thinking_icon") or self._style("divider") or self._style("detail")

    # ---- rendering internals ------------------------------------------------

    def _elapsed_ms(self) -> int:
        now = self._ended_at if self._ended_at is not None else self._clock()
        wall = max(0, int((now - self._started_at) * 1000))
        # Tool intervals can overlap. A single reported duration is a lower
        # bound on the group span even when events were buffered.
        return max(wall, max((item.duration_ms or 0 for item in self._tools()), default=0))

    def _spinner_frame(self) -> str:
        elapsed = max(0.0, self._clock() - self._started_at)
        return _SPINNER_FRAMES[int(elapsed / _SPINNER_TICK_SECONDS) % len(_SPINNER_FRAMES)]

    def _latest_thinking_preview(self, avail: int) -> str:
        if avail <= 0:
            return ""
        for item in reversed(self._items):
            if isinstance(item, ThinkingRow) and item.text.strip():
                if item is self._open_thinking:
                    return item.reel.view_line(avail)
                return summary_line(item.text, avail)
        return ""

    def _render_group_rows(self, width: int, *, for_page: bool) -> list[Text]:
        if not self._items:
            return []
        if not self.has_tools:
            # Multiple thinking segments without tools (rare fallback).
            rows: list[Text] = []
            for item in self._items:
                if isinstance(item, ThinkingRow):
                    item.lead = False
                    item.reel.expanded = self.expanded
                    rows.extend(item.rich_lines(width))
            return rows

        # The header keeps its spinner until the run settles, whether or not
        # a call is in flight; only the page animates, the scrollback does not.
        frame = self._spinner_frame() if for_page and not self.settled else None
        # Rows never reach the last column on the page, and the scrollback
        # keeps the rows the page showed.
        row_width = page_width(width)
        header = self._render_header(row_width, frame=frame, for_page=for_page)
        if self.expanded:
            return [header, *self._render_expanded_body(row_width, frame)]
        return [header, *self._render_tool_window(row_width, frame)]

    def _render_header(
        self,
        width: int,
        *,
        frame: str | None,
        for_page: bool,
    ) -> Text:
        limit = max(1, width)
        tools = self._tools()
        steps_label = plural(len(tools), "step")
        dur_text = format_duration(self._elapsed_ms())
        icon_style = self._rail_style()
        detail_style = self._style("detail")

        parts: list[tuple[str, Style | None]] = [("▾ ", icon_style)]
        if self.settled and self.expanded:
            parts.append((steps_label, self._bold_tool_style()))
            parts.append((f" · {_category_summary(tools)}", detail_style))
        else:
            finished = self.settled and all(item.finished for item in tools)
            marker_style = detail_style if finished else self._style("tool_running")
            parts.append((f"{frame or '●'} ", marker_style))
            parts.append(("Finished" if finished else "Running", self._bold_tool_style()))
            parts.append((f" · {steps_label}", detail_style))
        if dur_text:
            parts.append((f" · {dur_text}", detail_style))
        out = self._clip_styled(parts, limit)
        if not self.expanded:
            remaining = limit - out.cell_len - 2
            if remaining >= 8:
                preview = self._latest_thinking_preview(remaining)
                if preview:
                    out.append("  ")
                    out.append(preview, style=self._style("thinking") or "")
            if self.settled and for_page and out.cell_len + cell_len(_CTRL_O_HINT) <= limit:
                out.append(_CTRL_O_HINT, style=self._dim_detail_style() or "")
        return out

    def _render_tool_window(self, width: int, frame: str | None) -> list[Text]:
        tools = self._tools()
        if not tools:
            return []
        rail_width = cell_len(_RAIL)
        inner_width = max(1, width - rail_width)
        rail_style = self._rail_style()

        if len(tools) <= _VISIBLE_TOOLS:
            visible = tools
            hidden: list[ToolActivityItem] = []
        else:
            in_flight_indices = [i for i, t in enumerate(tools) if not t.finished]
            chosen = set(in_flight_indices[-_VISIBLE_TOOLS:])
            for idx in range(len(tools) - 1, -1, -1):
                if len(chosen) >= _VISIBLE_TOOLS:
                    break
                chosen.add(idx)
            visible = [tools[i] for i in sorted(chosen)]
            hidden = [t for i, t in enumerate(tools) if i not in chosen]

        rows: list[Text] = []
        if hidden:
            cats = _category_summary(hidden)
            summary = f"… {len(hidden)} earlier" + (f" ({cats})" if cats else "")
            line = Text()
            line.append(_RAIL, style=rail_style or "")
            line.append(_reel_clip_cells(summary, inner_width), style=self._style("detail") or "")
            if self.settled:
                self._append_highlights(line, hidden, width)
            rows.append(line)

        for item in visible:
            for row in item.rows(expanded=False, frame=frame):
                for wrapped in wrap_styled_cells(row, inner_width):
                    prefixed = Text()
                    prefixed.append(_RAIL, style=rail_style or "")
                    prefixed.append_text(wrapped)
                    rows.append(prefixed)
        return rows

    def _render_expanded_body(self, width: int, frame: str | None) -> list[Text]:
        rail_width = cell_len(_RAIL)
        inner_width = max(1, width - rail_width)
        rail_style = self._rail_style()
        thinking_style = self._style("thinking")
        thinking_icon_style = self._style("thinking_icon") or thinking_style
        rows: list[Text] = []

        for item in self._items:
            if isinstance(item, ThinkingRow):
                body_source = item.full_text
                if not body_source.strip():
                    continue
                head = Text()
                head.append(_RAIL, style=rail_style or "")
                head.append_text(
                    style_thinking_header(
                        "▾ thinking", icon_style=thinking_icon_style, text_style=thinking_style
                    )
                )
                rows.append(head)
                body_width = max(1, inner_width - 2)
                body_lines: list[str] = []
                for source in body_source.splitlines():
                    body_lines.extend(wrap_cells(source.rstrip(), body_width))
                while body_lines and not body_lines[0].strip():
                    body_lines.pop(0)
                while body_lines and not body_lines[-1].strip():
                    body_lines.pop()
                if len(body_lines) > _MAX_EXPANDED_THINKING_LINES:
                    hidden = len(body_lines) - _MAX_EXPANDED_THINKING_LINES
                    body_lines = [f"… {hidden} earlier lines", *body_lines[-_MAX_EXPANDED_THINKING_LINES :]]
                for text_line in body_lines:
                    row = Text()
                    row.append(_RAIL, style=rail_style or "")
                    if text_line:
                        row.append("  ")
                        row.append(text_line, style=thinking_style or "")
                    rows.append(row)
            else:
                for row in item.rows(expanded=True, frame=frame):
                    for wrapped in wrap_styled_cells(row, inner_width):
                        prefixed = Text()
                        prefixed.append(_RAIL, style=rail_style or "")
                        prefixed.append_text(wrapped)
                        rows.append(prefixed)
        return rows

    def _append_highlights(self, line: Text, hidden: list[ToolActivityItem], width: int) -> None:
        """Use spare space on the earlier-call row without repeating visible results."""
        sep = " · "
        sep_cells = cell_len(sep)
        avail = width - line.cell_len - sep_cells
        if avail <= 0:
            return
        highlights = self._collect_highlights(hidden)
        # Keep warnings/interruptions prioritized when space is tight.
        ordered = sorted(
            enumerate(highlights),
            key=lambda pair: (0 if pair[1].priority == 0 else 1, pair[0]),
        )

        chosen: list[tuple[int, _HighlightEntry]] = []
        used = 0
        for idx, (position, entry) in enumerate(ordered):
            remaining = len(ordered) - idx - 1
            more_reserve = cell_len(f"{sep}+{remaining} more") if chosen and remaining else 0
            entry_cells = cell_len(entry.plain)
            needed = (sep_cells if chosen else 0) + entry_cells
            # A partial command label without its outcome adds no useful information.
            if used + needed + more_reserve > avail:
                break
            chosen.append((position, entry))
            used += needed

        omitted = len(ordered) - len(chosen)
        # Priority decides which entries fit, never the order of visible calls.
        for _, entry in sorted(chosen):
            line.append(sep, style=self._style("detail") or "")
            for piece, key in entry.spans:
                line.append(piece, style=self._style(key) or "")
        if omitted > 0:
            suffix = f"+{omitted} more"
            if chosen and cell_len(line.plain) + sep_cells + cell_len(suffix) <= width:
                line.append(sep, style=self._style("detail") or "")
                line.append(suffix, style=self._style("detail") or "")

    def _collect_highlights(self, hidden: list[ToolActivityItem]) -> list[_HighlightEntry]:
        tools = [item for item in hidden if item.finished]
        if not tools:
            return []

        # Aggregate successful Edit/Write changes by path in first-seen order.
        file_stats: dict[str, dict[str, Any]] = {}
        file_paths_raw: list[str] = []
        for item in tools:
            if item.name not in ("Edit", "Write") or not item.ok or item.cancelled:
                continue
            data = data_dict(item.envelope)
            args = item.arguments or {}
            path = (data.get("path") if data else None) or args.get("file_path") or args.get("path")
            if not isinstance(path, str) or not path:
                continue
            file_paths_raw.append(path)
            diff = resolve_diff(
                {
                    "name": item.name,
                    "arguments": item.arguments,
                    "envelope": item.envelope,
                    "display": item.display,
                }
            )
            added = int(diff.get("added", 0)) if diff else 0
            removed = int(diff.get("removed", 0)) if diff else 0
            change = str((data or {}).get("change") or ("created" if item.name == "Write" else "modified"))
            if path not in file_stats:
                file_stats[path] = {"change": change, "added": added, "removed": removed}
            else:
                file_stats[path]["added"] += added
                file_stats[path]["removed"] += removed

        short_names = _short_display_paths(file_paths_raw) if file_paths_raw else {}
        emitted_files: set[str] = set()
        entries: list[_HighlightEntry] = []

        for item in tools:
            if item.name in ("Edit", "Write") and item.ok and not item.cancelled:
                data = data_dict(item.envelope)
                args = item.arguments or {}
                path = (data.get("path") if data else None) or args.get("file_path") or args.get("path")
                if isinstance(path, str) and path and path not in emitted_files and path in file_stats:
                    emitted_files.add(path)
                    info = file_stats[path]
                    label = short_names.get(path, path)
                    spans: list[tuple[str, str]] = [(label, ""), (" (", "detail")]
                    added, removed, change = info["added"], info["removed"], info["change"]
                    if added or removed:
                        if change == "created":
                            spans.append(("created ", "detail"))
                        if added:
                            spans.append((f"+{added}", "success"))
                        if added and removed:
                            spans.append((" ", "detail"))
                        if removed:
                            spans.append((f"-{removed}", "error"))
                    else:
                        spans.append((change, "detail"))
                    spans.append((")", "detail"))
                    entries.append(_HighlightEntry(priority=1, spans=spans))
                continue

            if item.name == "Bash":
                data = data_dict(item.envelope)
                raw_cmd = (item.arguments or {}).get("command")
                cmd_label = (
                    clip_cells(one_line(raw_cmd), _BASH_HIGHLIGHT_CELLS)
                    if isinstance(raw_cmd, str) and raw_cmd.strip()
                    else "Bash"
                )
                if item.cancelled or is_tool_interrupted("Bash", item.ok, item.envelope):
                    status = "timed out" if (data and data.get("timed_out")) else "cancelled"
                    entries.append(
                        _HighlightEntry(
                            priority=0,
                            spans=[(cmd_label, ""), (" (", "detail"), (status, "warning"), (")", "detail")],
                        )
                    )
                elif item.ok and data and data.get("backgrounded"):
                    cmd_id = data.get("command_id")
                    tag = f"backgrounded [{cmd_id}]" if isinstance(cmd_id, str) and cmd_id else "backgrounded"
                    entries.append(
                        _HighlightEntry(
                            priority=0,
                            spans=[(cmd_label, ""), (" (", "detail"), (tag, "warning"), (")", "detail")],
                        )
                    )
                elif has_negative_outcome("Bash", item.ok, item.envelope):
                    exit_code = data.get("exit_code") if data else None
                    tag = f"exit {exit_code}" if isinstance(exit_code, int) else (item.error_code or "failed")
                    entries.append(
                        _HighlightEntry(
                            priority=1,
                            spans=[(cmd_label, ""), (" (", "detail"), (tag, "detail"), (")", "detail")],
                        )
                    )
                else:
                    exit_code = data.get("exit_code") if data else None
                    tag = f"exit {exit_code}" if isinstance(exit_code, int) else "ok"
                    entries.append(
                        _HighlightEntry(
                            priority=2,
                            spans=[(cmd_label, ""), (" (", "detail"), (tag, "detail"), (")", "detail")],
                        )
                    )
                continue

            if item.cancelled or is_tool_interrupted(item.name, item.ok, item.envelope):
                entries.append(
                    _HighlightEntry(
                        priority=0,
                        spans=[(item.name, "tool"), (" (", "detail"), ("cancelled", "warning"), (")", "detail")],
                    )
                )
                continue

            if not item.ok:
                code = item.error_code
                if not code:
                    err = error_dict(item.envelope)
                    code = str(err.get("code")) if err and err.get("code") else "failed"
                entries.append(
                    _HighlightEntry(
                        priority=1,
                        spans=[(item.name, "tool"), (" (", "detail"), (code, "detail"), (")", "detail")],
                    )
                )
                continue

            if item.name == "Subagent":
                data = data_dict(item.envelope) or {}
                role = data.get("role") or (item.arguments or {}).get("role")
                display_id = data.get("display_id")
                title = data.get("title") or (item.arguments or {}).get("title")
                status = str(data.get("status", "ok"))
                head = (
                    f"Subagent [{display_id}]"
                    if isinstance(display_id, str) and display_id
                    else "Subagent"
                )
                if isinstance(title, str) and title.strip():
                    label = f"{head} {clip_cells(one_line(title), 28)}"
                elif isinstance(role, str) and role:
                    label = f"{head} {role}"
                else:
                    label = head
                status_key = "warning" if status == "started" else "detail"
                entries.append(
                    _HighlightEntry(
                        priority=0 if status == "started" else 2,
                        spans=[
                            (label, "tool"),
                            (" (", "detail"),
                            (status, status_key),
                            (")", "detail"),
                        ],
                    )
                )

        return entries

    def _clip_styled(self, parts: list[tuple[str, Style | None]], limit: int) -> Text:
        """Render ``(text, style)`` segments clipped to ``limit`` cells."""
        out = Text()
        used = 0
        for piece, style in parts:
            if not piece:
                continue
            width = cell_len(piece)
            if used + width <= limit:
                out.append(piece, style=style or "")
                used += width
                continue
            remaining = limit - used
            if remaining > 0:
                out.append(_reel_clip_cells(piece, remaining), style=style or "")
            break
        return out
