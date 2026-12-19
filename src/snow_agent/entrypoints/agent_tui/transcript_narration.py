"""The streamed model narration of one turn: thinking segments and the answer.

The answer pipeline turns ``TextDelta`` chunks into append-only Markdown
blocks smoothly: paragraphs merge into units, fenced code blocks and tables
stream line by line, and long unspaced prose splits at balanced boundaries.
Thinking arrives as one expandable row per segment. Both honor ``final_only``
and depend only on the emission core.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from rich.cells import cell_len
from rich.style import Style
from rich.text import Text

from .diagrams import preview_uri
from .markdown_render import format_code_lines, highlight_code_lines, wrap_styled_cells
from .presentation import heading
from .thinking_reel import render_thinking_rich_lines, thinking_commit_lines
from .transcript_blocks import _BlockEmitter

#: Rolling context cap (in lines) kept for Pygments multi-line highlighting
#: while streaming a very long fenced code block incrementally.
_FENCE_CONTEXT_MAX = 200

#: Block-level Markdown prefixes that should wait for a newline rather than
#: splitting mid-line at the low streaming threshold.
_BLOCK_PREFIX_RE = re.compile(r"^\s*(?:#|[-*+]\s|\d+[.)]\s|>|\||`{3}|~{3})")

#: CJK clause/sentence punctuation preferred when splitting unspaced paragraphs.
_CJK_BREAK_PUNCT = frozenset("。！？；，、：）」』】")

_FENCE_OPEN_RE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)$")
_TABLE_LINE_RE = re.compile(r"\s*\|")


@dataclass
class _FenceState:
    """State of an open fenced code block streamed incrementally."""

    marker: str
    info: str
    lines: list[str]
    emitted: int = 0
    header_emitted: bool = False

    @property
    def mermaid(self) -> bool:
        return bool(self.info) and self.info.split(maxsplit=1)[0].lower() == "mermaid"


class _NarrationBlocks(_BlockEmitter):
    """Thinking and answer streaming for the active turn."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Per-turn state (reset by the writer's ``_reset_turn``).
        self._text_kind = "text"  # block kind of the answer pipeline's units
        self._streamed = ""  # raw answer text streamed this turn
        self._thinking = ""  # current thinking segment, not yet summarized
        # Whether the current visual thinking row prints a separator blank;
        # decided when the row enters the stream, asked by the page.
        self._thinking_lead = False
        self._held: str | None = None  # last answer line, awaiting its context
        self._line = ""  # answer text after the last newline
        self._fence: _FenceState | None = None
        self._table: list[str] | None = None
        self._blank_pending = False  # collapsed blank line before the next unit
        self._text_emitted = False  # any answer content printed in this block

    def show_plan(self, plan: str) -> None:
        """The submitted plan under a label, ahead of its confirmation card: a
        block of its own kind, set apart from the narration, in every view."""
        self._text_kind = "plan"
        try:
            self._block("plan", [(heading("Plan submitted"), "")])
            self._feed_answer(plan if plan.endswith("\n") else plan + "\n")
            self._flush_answer()
        finally:
            self._text_kind = "text"

    # ---- thinking ------------------------------------------------------------

    def _notify_thinking(self, kind: str, text: str) -> bool:
        listener = self.on_thinking
        if listener is None:
            return False
        return bool(listener(kind, text))

    def thinking_lead_blank(self) -> bool:
        """Whether the current visual thinking row prints a separator blank."""
        return self._thinking_lead

    def _stream_thinking(self, text: str) -> None:
        """One-line live row. A new segment first prints any answer already buffered."""
        if not text:
            return
        if not self._thinking:
            self._flush_answer()
            if self.visual_thinking:
                # The page row enters the stream here. Store its separator
                # decision from the pre-thinking state, then count it like a
                # composed thinking block so later blocks separate the same
                # way they would around a printed one. A segment final-only
                # hides is recorded concealed and never prints: it takes the
                # separator decision alone.
                self._thinking_lead = bool(
                    self._emitted and not self._at_blank and self._last_kind != "thinking"
                )
                if not self.final_only:
                    self._emitted = True
                    self._at_blank = False
                    self._last_kind = "thinking"
        self._thinking += text
        self._notify_thinking("delta", text)

    def _close_thinking(self) -> None:
        """Leave the segment where it happened: an expandable row, or one transcript line.

        The row stays on the page (collapsed unless tool detail is on).
        Headless runs have no row, so the same line is printed.
        """
        text, self._thinking = self._thinking, ""
        if not text.strip():
            return
        if self.final_only and not self._records_hidden_activity:
            self._notify_thinking("drop", "")
            return
        expanded = self._notify_thinking("close", text)
        if self.visual_thinking:
            return
        lines = thinking_commit_lines(text, self.width, expanded=expanded)
        if not lines:
            return
        if self._palette is None:
            self._block("thinking", [(line, "thinking") for line in lines])
            return
        styled = render_thinking_rich_lines(
            lines,
            expanded=expanded,
            icon_style=self._style("thinking_icon"),
            text_style=self._style("thinking"),
        )
        self._block("thinking", [(row, "") for row in styled])

    # ---- answer streaming ------------------------------------------------------

    def _feed_answer(self, chunk: str) -> None:
        buf = self._line + chunk
        self._line = ""
        while True:
            newline = buf.find("\n")
            if newline < 0:
                break
            self._answer_line(buf[:newline])
            buf = buf[newline + 1 :]
        self._line = buf
        if self._fence is not None:
            if not self._fence.mermaid and len(self._fence.lines) > self._fence.emitted:
                self._emit_fence(self._fence, close=False)
            return
        self._split_paragraph()

    def _answer_line(self, line: str) -> None:
        if self._fence is not None:
            state = self._fence
            closer = rf"{state.marker[0]}{{{len(state.marker)},}}\s*"
            if re.fullmatch(r" {0,3}" + closer, line):
                self._fence = None
                if state.mermaid and self._emit_diagram(state.lines):
                    return
                self._emit_fence(state, close=True)
            else:
                state.lines.append(line)
            return
        if line.strip() == "":
            self._flush_table()
            self._answer_blank()
            return
        if _TABLE_LINE_RE.match(line):
            if self._table is None:
                self._render_held()
                self._table = []
            self._table.append(line)
            return
        opening = _FENCE_OPEN_RE.match(line)
        if opening is not None:
            self._flush_table()
            self._render_held()
            self._fence = _FenceState(
                marker=opening.group(1), info=opening.group(2).strip(), lines=[]
            )
            return
        self._flush_table()
        if self._held is not None and self._merges(line):
            self._held += "\n" + line
            return
        self._render_held()
        self._held = line

    def _merges(self, line: str) -> bool:
        """Whether ``line`` continues the held unit (indent or setext rule)."""
        if line[:1] in (" ", "\t"):
            return True
        stripped = line.strip()
        return bool(stripped) and set(stripped) <= {"=", "-"}

    def _answer_blank(self) -> None:
        if self._held is not None:
            self._render_held()
        if self._held is None and not self._text_emitted:
            return  # leading blank of a text block
        self._blank_pending = True

    def _render_held(self) -> None:
        if self._held is None:
            return
        source, self._held = self._held, None
        self._render_unit(source)

    def _render_unit(self, source: str) -> None:
        entries: list[tuple[str | Text, str]] = []
        if self._blank_pending:
            entries.append(("", ""))
        entries.extend((line, "") for line in self._render_markdown(source))
        if self._block(self._text_kind, entries):
            self._text_emitted = True
        self._blank_pending = False

    def _emit_diagram(self, lines: list[str]) -> bool:
        """Only a matching closing fence commits a preview, never an interrupted flush."""
        source = "\n".join(lines)
        uri = preview_uri(source) if source.strip() else None
        if not uri:
            return False
        title = Text("❄  Mermaid ↗", style=self._style("user_prefix") or "")
        url = Text(uri, style=self._style("note") or "")
        rows: list[tuple[str | Text, str]] = [("", "")] if self._blank_pending else []
        for label in (title, url):
            label.stylize(Style(link=uri))
            rows.extend((row, "") for row in wrap_styled_cells(label, self.row_width))
        details = format_code_lines(
            [Text(line) for line in lines], self.row_width, border_style=self._style("border"),
            open_cap=True, close_cap=True,
        )
        self._emit_tool_pair(
            call_id="", kind=self._text_kind, closed_rows=rows,
            opened_rows=rows + [(row, "") for row in details],
            live=False, lead_blank=False,
        )
        self._blank_pending = False
        self._text_emitted = True
        return True

    def _emit_fence(self, state: _FenceState, *, close: bool) -> None:
        """Emit newly completed lines of a fenced code block smoothly."""
        pending = len(state.lines) - state.emitted
        if pending <= 0 and not (close and state.header_emitted):
            return
        open_cap = not state.header_emitted
        highlighted = (
            highlight_code_lines(
                state.lines,
                state.info,
                start_index=state.emitted,
                styled=self._palette is not None,
            )
            if pending > 0
            else []
        )
        label = "" if state.info.lower() in ("", "text", "default") else state.info
        rows = format_code_lines(
            highlighted,
            self.row_width,
            border_style=self._style("border"),
            label=label,
            open_cap=open_cap,
            close_cap=close,
        )
        entries: list[tuple[str | Text, str]] = []
        if open_cap and self._blank_pending:
            entries.append(("", ""))
        entries.extend((row, "") for row in rows)
        if self._block(self._text_kind, entries, suppress_blank=not open_cap):
            self._text_emitted = True
        if open_cap:
            self._blank_pending = False
            state.header_emitted = True
        state.emitted = len(state.lines)
        if len(state.lines) > _FENCE_CONTEXT_MAX and state.emitted >= _FENCE_CONTEXT_MAX // 2:
            drop = len(state.lines) - (_FENCE_CONTEXT_MAX // 2)
            del state.lines[:drop]
            state.emitted -= drop

    def _flush_table(self) -> None:
        if not self._table:
            self._table = None
            return
        source = "\n".join(self._table)
        self._table = None
        self._render_unit(source)

    def _split_paragraph(self) -> None:
        """Stream long newline-less prose smoothly at balanced boundaries."""
        if self._fence is not None or self._table is not None:
            return
        buf = self._line
        if not buf or _BLOCK_PREFIX_RE.match(buf):
            return
        width = self.row_width
        lookahead = min(24, max(8, width // 3))
        total_cells = cell_len(buf)
        if total_cells < width + lookahead:
            return
        max_cells = width if total_cells < 2 * width else max(width, total_cells - lookahead)
        idx = self._balanced_split(buf, max_cells)
        if idx is None:
            return
        prefix = buf[:idx].rstrip()
        if not prefix:
            return
        self._render_held()
        self._line = buf[idx:].lstrip(" ")
        self._render_unit(prefix)

    def _balanced_split(self, buf: str, max_cells: int) -> int | None:
        """Last boundary within ``max_cells`` whose left side keeps inline Markdown
        balanced (even backticks / ``**`` / ``*`` and closed ``[...]``).

        Prefers whitespace boundaries; falls back to CJK punctuation or wide
        character boundaries so unspaced CJK prose also streams smoothly.
        """
        ticks = bolds = singles = brackets = 0
        cells = 0
        best_ws: int | None = None
        best_ws_cells = 0
        best_cjk: int | None = None
        idx = 0
        length = len(buf)
        while idx < length:
            char = buf[idx]
            wide = max(1, cell_len(char))
            if cells + wide > max_cells:
                break
            if char == "`":
                ticks += 1
            elif ticks % 2 == 0:
                if char == "*" and idx + 1 < length and buf[idx + 1] == "*":
                    bolds += 1
                    cells += 2
                    idx += 2
                    continue
                if char == "*":
                    singles += 1
                elif char == "[":
                    brackets += 1
                elif char == "]" and brackets > 0:
                    brackets -= 1
            cells += wide
            idx += 1
            if ticks % 2 == 0 and bolds % 2 == 0 and singles % 2 == 0 and brackets == 0:
                if char.isspace():
                    best_ws = idx
                    best_ws_cells = cells
                elif char in _CJK_BREAK_PUNCT or wide == 2:
                    best_cjk = idx
        if best_ws is not None and (
            best_cjk is None or best_ws_cells >= max_cells // 2
        ):
            return best_ws
        return best_cjk

    def _flush_answer(self) -> None:
        """Print everything the answer pipeline still holds, in order."""
        # The incomplete last line re-enters the pipeline first so it can
        # still merge into a fence buffer, table or the held unit.
        tail, self._line = self._line, ""
        if tail.strip() or (self._fence is not None and tail):
            self._answer_line(tail)
        if self._fence is not None:
            state, self._fence = self._fence, None
            self._emit_fence(state, close=True)
        self._flush_table()
        self._render_held()
        self._blank_pending = False

    def _reset_answer(self) -> None:
        self._held = None
        self._line = ""
        self._fence = None
        self._table = None
        self._blank_pending = False
        self._text_emitted = False

    def _drop_or_flush_answer(self) -> None:
        """Normal mode keeps streamed narration visible; final-only drops it."""
        if self.final_only:
            self._reset_answer()
        else:
            self._flush_answer()
        self._streamed = ""

    def _discard_incomplete_stream(self) -> None:
        """Drop an unfinished thinking row and answer buffer before a silent retry."""
        self._thinking = ""
        self._notify_thinking("drop", "")
        self._streamed = ""
        self._reset_answer()

    def _reset_narration(self) -> None:
        self._streamed = ""
        self._thinking = ""
        self._reset_answer()
