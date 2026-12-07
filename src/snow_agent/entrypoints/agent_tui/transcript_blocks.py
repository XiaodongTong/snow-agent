"""The append-only block engine of the inline transcript and the blocks that
belong to no model turn: the banner, dividers, posted notes and errors,
command results and the resumed-session replay.

``_BlockEmitter`` is the base every block family builds on. It owns the emit
sink, the width, the view switches, the page hooks and the transcript-level
cursor (the last block kind, whether anything was emitted and whether the
transcript sits after a blank line), together with the primitives that compose
and write one block. The families in ``transcript_narration``,
``transcript_tools`` and ``transcript_goal`` extend it; they never import one
another, and ``transcript.TranscriptWriter`` combines them. Nothing here
depends on Textual or the App.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from io import StringIO
from typing import Any

from rich.cells import cell_len
from rich.console import Console
from rich.style import Style
from rich.text import Text

from .brand import render_banner_rows
from .markdown_render import SnowMarkdown
from .palette import MARKDOWN_THEME, TranscriptPalette
from .presentation import heading
from .tool_render import TOOL_DETAIL_DISPLAY_BYTES as TOOL_DETAIL_DISPLAY_BYTES
from .tool_render import TOOL_RESULT_DISPLAY_BYTES as TOOL_RESULT_DISPLAY_BYTES

#: Replay caps for a resumed session's per-turn reply preview: long Markdown
#: answers must never flood the scrollback on resume.
_REPLAY_REPLY_CHARS = 400
_REPLAY_REPLY_LINES = 6

#: SGR runs and OSC-8 hyperlink wrappers; only used to detect blank lines in
#: styled Markdown output, never emitted by this module itself.
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m|\x1b\]8;;[^\x1b]*(?:\x1b\\|\x07)")


class _BlockEmitter:
    """Emission core shared by every transcript block family.

    Subclasses call ``_block`` with ``(line, palette key)`` entries to append
    one block, and ``_emit_tool_pair`` to hand one live row in both of its
    shapes to the page.
    """

    def __init__(
        self,
        emit: Callable[[str], None],
        *,
        width: int = 80,
        palette: TranscriptPalette | None = None,
    ) -> None:
        self._emit = emit
        self.width = int(width)
        self.final_only = False
        self.tool_detail = False
        self.visual_thinking = False
        self._palette = palette
        # ``delta`` / ``close`` / ``drop``. When ``visual_thinking`` is set,
        # the expandable row is the on-page block and close does not also
        # print a second copy.
        self.on_thinking: Callable[[str, str], bool] | None = None
        # One finished tool row in both shapes (the line alone, and with its
        # detail). The page shows the shape the tool-detail switch asks for,
        # also for a row that was on it already when the switch was flipped.
        self.on_tool_row: Callable[[str, str], None] | None = None
        # Live tool / verification lifecycle hook: ``(phase, key, closed, opened)``
        # where ``phase`` is ``"start"`` or ``"finish"`` so the live page shows
        # in-progress rows at their exact position and converges them in place.
        self.on_tool_event: Callable[[str, str, str, str], None] | None = None
        # ``(tool name, arguments)`` of a starting Plan-mode tool, once the
        # narration settled: its card covers the live page, so the host
        # settles the page into the scrollback first.
        self.on_card: Callable[[str, dict[str, Any] | None], None] | None = None
        # Transcript-level state (never reset between turns).
        self._last_kind: str | None = None
        self._emitted = False
        self._at_blank = True  # transcript start counts as "after a blank"
        self._layout: Console | None = None

    def banner(
        self,
        title: str,
        model: str,
        *,
        workspace: str = "",
        branch: str = "",
    ) -> None:
        """Print the branded snowflake banner with version, model and workspace."""
        rows = render_banner_rows(
            title,
            model,
            width=max(1, self.width),
            workspace=workspace,
            branch=branch,
            styled=self._palette is not None,
        )
        self._block("banner", [(row, "") for row in rows])

    def divider(self, text: str) -> None:
        """One ``── text ───…`` rule line; overlong text wraps like a note."""
        base = f"── {text} "
        pad = self.width - cell_len(base)
        if pad < 0:
            self._block("divider", [(row, "divider") for row in self._hang(text, 2)])
            return
        self._block("divider", [(base + "─" * pad, "divider")])

    def post_line(self, text: str, kind: str) -> None:
        """Post a session-level line outside any turn block."""
        if kind not in ("note", "error"):
            raise ValueError(f"unsupported post_line kind: {kind!r}")
        self._block(kind, [(row, kind) for row in self._hang(text, 2)])

    def post_result(self, title: str, rows: list[Text]) -> None:
        """Append a styled command result with width-aware, background-free rows."""
        width = max(1, self.width)
        indent = min(2, width - 1)
        layout = self._layout_console()
        entries = [(line, "") for line in heading(title).wrap(layout, width)]
        for row in rows:
            for line in row.wrap(layout, width - indent):
                line.rstrip()
                entries.append((Text(" " * indent).append_text(line), ""))
        self._block("command-result", entries, force_blank=True)

    def post_exchange(self, rows: list[tuple[str, str]]) -> None:
        """What the user answered a Plan-mode tool: one block of ``(text, key)``
        rows that, like a steer, prints in every view."""
        self._block(
            "steer",
            [
                entry
                for text, key in rows
                for entry in self._anchored_entries(
                    text, indent=2, prefix="", prefix_key=key, body_key=key
                )
            ],
        )

    def replay_session(
        self,
        session_id: str,
        turns: Any,
        *,
        total_turns: int,
        model_id: str,
        max_recent: int = 3,
    ) -> None:
        """Append the resume separator and the most recent turns' summaries.

        Purely additive presentation for a restored session: a divider, an
        omission note and compact per-turn summary rows into the regular
        scrollback. It never clears, never rewrites printed lines and never
        opens an alternate screen; the full restored history lives in the
        model context, not on screen.
        """
        self.divider(f"resumed {session_id} · {total_turns} turns · {model_id}")
        if total_turns > max_recent:
            self._block(
                "note",
                [
                    (
                        f"… {total_turns - max_recent} earlier turn(s) omitted"
                        " (full history loaded in model context)",
                        "note",
                    )
                ],
            )
        for turn in list(turns)[-max_recent:]:
            self._block(
                "user",
                self._user_entries(str(getattr(turn, "user_preview", "") or "")),
                force_blank=True,
            )
            entries: list[tuple[str, str]] = []
            calls = int(getattr(turn, "tool_call_count", 0) or 0)
            if calls > 0:
                entries.append((f"  · {calls} tool call(s)", "detail"))
            files = getattr(turn, "files", ()) or ()
            if files:
                labels = ", ".join(
                    f"{item.get('path')} ({item.get('change')})" for item in files
                )
                entries.append((f"  files: {labels}", "detail"))
            reply = self._replay_reply_preview(getattr(turn, "reply_preview", "") or "")
            if reply:
                entries.append((f"  {reply}", "detail"))
            if entries:
                self._block("detail", entries)

    def _replay_reply_preview(self, reply: str) -> str:
        """A compact reply preview for the replay block (chars and lines cap)."""
        source = reply.strip()
        if not source:
            return ""
        rows = self._wrap(source, max(1, self.width - 4))
        clipped = len(rows) > _REPLAY_REPLY_LINES or len(source) > _REPLAY_REPLY_CHARS
        text = "\n  ".join(rows[:_REPLAY_REPLY_LINES])
        if clipped:
            text = text[:_REPLAY_REPLY_CHARS].rstrip() + " …"
        return text

    def _emit_tool_pair(
        self,
        *,
        call_id: str,
        kind: str,
        closed_rows: list[tuple[str | Text, str]],
        opened_rows: list[tuple[str | Text, str]],
        live: bool,
        lead_blank: bool,
    ) -> None:
        """Emit one compact/expanded pair to the live page or scrollback."""
        effective_lead = (
            lead_blank
            if live
            else bool(self._emitted and not self._at_blank and self._last_kind != kind)
        )
        closed = self._compose_with_lead(closed_rows, lead_blank=effective_lead)
        opened = self._compose_with_lead(opened_rows, lead_blank=effective_lead)
        if not closed:
            return
        if not live:
            self._mark_written(closed)
            self._last_kind = kind
        if self.on_tool_event is not None:
            self.on_tool_event("finish", call_id, closed, opened)
        elif self.on_tool_row is not None:
            self.on_tool_row(closed, opened)
        else:
            self._write(opened if self.tool_detail else closed)

    # ---- emission core -------------------------------------------------------

    def _block(
        self,
        kind: str,
        entries: list[tuple[str | Text, str]],
        *,
        force_blank: bool = False,
        suppress_blank: bool = False,
    ) -> bool:
        """Emit one block of ``(text, palette key)`` lines as a single chunk.

        A kind change inserts one separator blank line, with exceptions passed
        via ``force_blank`` (user turns) and ``suppress_blank`` (files after
        the answer). Blank lines never double up and never open the
        transcript. Markdown lines arrive pre-styled with an empty key and are
        written verbatim; Rich ``Text`` entries preserve multi-span styles.
        Returns whether anything was emitted.
        """
        chunk = self._compose(
            kind, entries, force_blank=force_blank, suppress_blank=suppress_blank
        )
        if not chunk:
            return False
        self._write(chunk)
        self._last_kind = kind
        return True

    def _compose(
        self,
        kind: str,
        entries: list[tuple[str | Text, str]],
        *,
        force_blank: bool = False,
        suppress_blank: bool = False,
    ) -> str:
        """The chunk ``_block`` would emit for ``entries``; nothing is written."""
        want_blank = (force_blank or kind != self._last_kind) and not suppress_blank
        lead_blank = bool(want_blank and self._emitted and not self._at_blank)
        return self._compose_with_lead(entries, lead_blank=lead_blank)

    def _compose_with_lead(
        self,
        entries: list[tuple[str | Text, str]],
        *,
        lead_blank: bool,
    ) -> str:
        """Render ``entries`` with an explicit leading separator blank decision."""
        out: list[tuple[str | Text, str]] = []
        if lead_blank:
            out.append(("", ""))
        for item, key in entries:
            plain = item.plain if isinstance(item, Text) else item
            if plain.strip() == "":
                if out:
                    prev = out[-1][0]
                    prev_plain = prev.plain if isinstance(prev, Text) else prev
                    if prev_plain.strip() == "":
                        continue
                elif not self._emitted or self._at_blank:
                    continue
            out.append((item, key))
        if not out or all(
            (item.plain if isinstance(item, Text) else item).strip() == ""
            for item, _ in out
        ):
            return ""
        if self._palette is None:
            parts: list[str] = []
            for item, _ in out:
                plain = item.plain if isinstance(item, Text) else item
                parts.append(plain + "\n" if plain else "\n")
            return "".join(parts)
        console = self._console()
        for item, key in out:
            if isinstance(item, Text):
                if not item.plain:
                    console.file.write("\n")
                else:
                    console.print(item, end="\n", overflow="ignore", crop=False)
            elif not item or not key:
                console.file.write(item + "\n" if item else "\n")
            else:
                console.print(Text(item), style=self._style(key))
        return console.file.getvalue()

    def _write(self, chunk: str) -> None:
        if not chunk:
            return
        self._mark_written(chunk)
        self._emit(chunk)

    def _mark_written(self, chunk: str) -> None:
        self._emitted = True
        self._at_blank = chunk.endswith("\n\n") or chunk == "\n"

    def _style(self, key: str) -> Style | None:
        if self._palette is None:
            return None
        palette = self._palette
        style = getattr(palette, key, None)
        if style is not None:
            return style
        fallbacks: dict[str, tuple[Style | None, ...]] = {
            "user_prefix": (palette.user,),
            "steer": (palette.user,),
            "steer_prefix": (palette.steer, palette.user),
            "thinking_icon": (palette.thinking,),
            "tool_running": (palette.tool, palette.note),
            "tool_ok": (palette.success, palette.files, palette.tool),
            "tool_error": (palette.error, palette.tool),
            "success": (palette.files, palette.note),
            "warning": (palette.note,),
            "border": (palette.divider, palette.detail),
        }
        for candidate in fallbacks.get(key, ()):
            if candidate is not None:
                return candidate
        return None

    def _console(self) -> Console:
        styled = self._palette is not None
        # Rich honors ``width`` only when ``height`` is also given; without it
        # the console wraps at the ambient terminal size instead of ``width``.
        return Console(
            file=StringIO(),
            width=max(1, self.width),
            height=1,
            force_terminal=styled,
            color_system="truecolor" if styled else None,
            theme=MARKDOWN_THEME if styled else None,
        )

    def _layout_console(self) -> Console:
        """Reusable plain console for wrap-only measurements."""
        if self._layout is None:
            self._layout = Console(file=StringIO(), width=80)
        self._layout.width = max(1, self.width)
        return self._layout

    def _wrap(self, text: str, avail: int) -> list[str]:
        """Fold ``text`` into visual rows of ``avail`` columns (CJK aware)."""
        rows = Text(text).wrap(self._layout_console(), max(1, avail))
        return [row.plain.rstrip() for row in rows] or [""]

    def _hang(self, text: str, indent: int, first: str = "") -> list[str]:
        """Wrap ``text`` with ``indent``-space hanging indent and first prefix."""
        avail = max(1, self.width - indent)
        rows: list[str] = []
        for i, source in enumerate(text.splitlines() or [""]):
            for j, row in enumerate(self._wrap(source, avail)):
                rows.append((first if i == 0 and j == 0 else " " * indent) + row)
        return rows

    def _anchored_entries(
        self, text: str, *, indent: int, prefix: str, prefix_key: str, body_key: str
    ) -> list[tuple[str | Text, str]]:
        """Wrap ``text`` with a differently-styled leading anchor glyph/label."""
        rows = self._hang(text, indent, prefix)
        if self._palette is None:
            return [(row, body_key) for row in rows]
        p_style = self._style(prefix_key)
        b_style = self._style(body_key)
        entries: list[tuple[str | Text, str]] = []
        for index, row in enumerate(rows):
            if index == 0 and row.startswith(prefix):
                styled = Text()
                styled.append(prefix, style=p_style or "")
                styled.append(row[len(prefix) :], style=b_style or "")
                entries.append((styled, ""))
            else:
                entries.append((Text(row, style=b_style or ""), ""))
        return entries

    def _user_entries(self, text: str) -> list[tuple[str | Text, str]]:
        return self._anchored_entries(
            text, indent=2, prefix="❯ ", prefix_key="user_prefix", body_key="user"
        )

    def _render_markdown(self, source: str) -> list[str]:
        """Render one Markdown unit at the current width, rstripped."""
        console = self._console()
        style = self._style("text") or "none"
        console.print(SnowMarkdown(source, justify="default", hyperlinks=False, style=style))
        lines = []
        for line in console.file.getvalue().splitlines():
            line = line.rstrip()
            if line and _ANSI_RE.sub("", line).strip() == "":
                line = ""  # styled margin row: keep it a plain blank line
            lines.append(line)
        return lines
