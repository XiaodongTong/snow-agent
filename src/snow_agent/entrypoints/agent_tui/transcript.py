"""Inline transcript: turn events rendered as append-only text chunks.

The inline TUI never owns the screen: finalized lines go into the terminal's
normal buffer and the terminal's own scrollback handles scrolling. This module
is the presentation layer for that; it consumes the same turn events as the
widget view and hands newline-terminated chunks to an injected ``emit``
callable. One public call produces one ``emit`` chunk where practical (the
terminal path clears and redraws its live region around every chunk), a
``TranscriptPalette`` turns lines into SGR-styled output, and nothing here
depends on Textual or the App.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from io import StringIO
from typing import Any

from rich.cells import cell_len
from rich.console import Console
from rich.style import Style
from rich.text import Text

from ...core.agent_background import (
    BackgroundDelivery,
    SubagentNotification,
    background_delivery_id,
)
from ...core.agent_goal import CheckOutcome, GoalSnapshot, ReviewVerdict
from ...core.agent_inbox import InboxItem
from ...core.agent_loop import (
    BackgroundNotificationDelivered,
    SteerInjected,
    TextDelta,
    ThinkingDelta,
    ToolCallFinished,
    ToolCallStarted,
    TurnCancelled,
    TurnEvent,
    TurnFailed,
    TurnFinished,
    UsageUpdated,
)
from ...core.agent_plan import INTERACTIVE_TOOLS
from .brand import render_banner_rows
from .markdown_render import SnowMarkdown, format_code_lines, highlight_code_lines
from .palette import MARKDOWN_THEME, TranscriptPalette
from .presentation import heading
from .thinking_reel import render_thinking_rich_lines, thinking_commit_lines
from .tool_render import (
    DURATION_DISPLAY_MIN_MS,
    is_background_failure,
    is_tool_failure,
    render_background_cancelled,
    render_background_completed,
    render_goal_check_cancelled,
    render_goal_check_finished,
    render_goal_check_running,
    render_goal_review_cancelled,
    render_goal_review_running,
    render_goal_review_verdict,
    render_tool_cancelled,
    render_tool_finished,
    render_tool_running,
)
from .tool_render import TOOL_DETAIL_DISPLAY_BYTES as TOOL_DETAIL_DISPLAY_BYTES
from .tool_render import TOOL_RESULT_DISPLAY_BYTES as TOOL_RESULT_DISPLAY_BYTES
from .tool_render import (
    clip_utf8 as _clip_utf8,
)

#: Rolling context cap (in lines) kept for Pygments multi-line highlighting
#: while streaming a very long fenced code block incrementally.
_FENCE_CONTEXT_MAX = 200

#: Block-level Markdown prefixes that should wait for a newline rather than
#: splitting mid-line at the low streaming threshold.
_BLOCK_PREFIX_RE = re.compile(r"^\s*(?:#|[-*+]\s|\d+[.)]\s|>|\||`{3}|~{3})")

#: CJK clause/sentence punctuation preferred when splitting unspaced paragraphs.
_CJK_BREAK_PUNCT = frozenset("。！？；，、：）」』】")

#: Replay caps for a resumed session's per-turn reply preview: long Markdown
#: answers must never flood the scrollback on resume.
_REPLAY_REPLY_CHARS = 400
_REPLAY_REPLY_LINES = 6

_FENCE_OPEN_RE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)$")
_TABLE_LINE_RE = re.compile(r"\s*\|")
#: SGR runs and OSC-8 hyperlink wrappers; only used to detect blank lines in
#: styled Markdown output, never emitted by this module itself.
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m|\x1b\]8;;[^\x1b]*(?:\x1b\\|\x07)")


@dataclass
class _FenceState:
    """State of an open fenced code block streamed incrementally."""

    marker: str
    info: str
    lines: list[str]
    emitted: int = 0
    header_emitted: bool = False


class TranscriptWriter:
    """Renders turn events into newline-terminated chunks via ``emit``.

    ``width`` is the terminal column count used for wrapping; ``final_only``
    hides process content (thinking / tool rows / interim narration) and
    streams only the final answer plus errors; ``tool_detail`` appends each
    tool row's args / result block. All three are plain writable attributes
    and apply to later output only.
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
        self._printed_bg_ids: set[str] = set()
        self._text_kind = "text"  # block kind of the answer pipeline's units
        # Per-turn state (reset by begin_turn / finish_turn).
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
        self._calls: dict[str, dict[str, Any]] = {}
        self._active_goal_check: tuple[str, int, int, str, bool] | None = None
        self._active_goal_review: tuple[str, bool] | None = None
        self._layout: Console | None = None

    # ---- public API ----------------------------------------------------------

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

    def reset_screen(self) -> None:
        """The transcript starts over: the next block opens a new first screen."""
        self._last_kind = None
        self._emitted = False
        self._at_blank = True
        self._printed_bg_ids.clear()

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

    def show_background_completed(self, notification: BackgroundDelivery) -> None:
        """Append one completion row per background run."""
        run_id = background_delivery_id(notification)
        if run_id in self._printed_bg_ids:
            return
        self._printed_bg_ids.add(run_id)
        if isinstance(notification, SubagentNotification):
            result = notification.result
            if self.final_only and result["ok"]:
                return
            closed_rows, opened_rows = render_tool_finished(
                {"name": "Subagent", "envelope": result},
                ok=result["ok"],
                error_code=result.get("error", {}).get("code"),
                duration_ms=None,
                width=self.width,
                style_for=self._style,
            )
        else:
            if self.final_only and not is_background_failure(notification):
                return
            closed_rows, opened_rows = render_background_completed(
                notification, width=self.width, style_for=self._style
            )
        self._emit_tool_pair(
            call_id=f"bg-done-{run_id}",
            kind="tool",
            closed_rows=closed_rows,
            opened_rows=opened_rows,
            live=False,
            lead_blank=False,
        )

    def begin_turn(self, text: str) -> None:
        """Start a user turn: flush leftovers, then print the ``❯ `` block."""
        self.finish_turn()
        self._reset_turn()
        self._block("user", self._user_entries(text), force_blank=True)

    async def show_event(self, event: TurnEvent) -> None:
        """Present one loop event; sync work behind the session's await."""
        if isinstance(event, UsageUpdated):
            # Per-request usage updates only feed the status bar and /usage;
            # printing them here would spam the append-only scrollback.
            return
        if isinstance(event, ThinkingDelta):
            if not self.final_only:
                self._stream_thinking(event.text)
        elif isinstance(event, TextDelta):
            self._close_thinking()
            self._streamed += event.text
            if not self.final_only:
                self._feed_answer(event.text)
        elif isinstance(event, ToolCallStarted):
            self._start_call(event)
        elif isinstance(event, ToolCallFinished):
            self._finish_call(event)
        elif isinstance(event, SteerInjected):
            self._close_thinking()
            # A steer cuts the streamed narration like a tool start: normal
            # mode keeps it visible, final-only drops it unprinted. The steer
            # block itself prints in both modes - it is a user-authored
            # boundary explaining the coming change of direction.
            self._drop_or_flush_answer()
            self._steer_block(event.items)
        elif isinstance(event, BackgroundNotificationDelivered):
            self._close_thinking()
            self._drop_or_flush_answer()
            for notif in event.notifications:
                self.show_background_completed(notif)
        elif isinstance(event, TurnFinished):
            self._close_thinking()
            self._show_reply(event.reply, event.files)
        elif isinstance(event, TurnFailed):
            self._close_thinking()
            self._drop_or_flush_answer()
            self._abandon_calls()
            self._error_block(event.code, event.message, event.next_steps)
            self._rolled_back_note(len(event.rolled_back_steers), "the failed turn")
            self._files_note(event.files)
        elif isinstance(event, TurnCancelled):
            self._close_thinking()
            self._drop_or_flush_answer()
            self._abandon_calls()
            for info in event.terminated_background:
                rows = render_background_cancelled(
                    info, width=self.width, style_for=self._style
                )
                self._emit_tool_pair(
                    call_id=f"bg-cancel-{info.command_id}",
                    kind="tool",
                    closed_rows=rows,
                    opened_rows=rows,
                    live=False,
                    lead_blank=False,
                )
            self._block("note", [("turn cancelled.", "note")])
            self._rolled_back_note(len(event.rolled_back_steers), "the cancelled turn")
            self._files_note(event.files)

    def finish_turn(self) -> None:
        """End the turn: flush pending text and in-flight calls, reset state.

        Safe to call at any point, including when no turn is active; a second
        call emits nothing.
        """
        self._close_thinking()
        self._flush_answer()
        self._abandon_calls()
        self._reset_turn()

    # ---- goal loop blocks (append-only, like every other block) -----------------

    def goal_started(self, snapshot: GoalSnapshot) -> None:
        """The ``goal started`` divider plus a one-line objective preview."""
        criteria = snapshot.criteria
        checks = len(criteria.checks)
        noun = "check" if checks == 1 else "checks"
        tail = " + reviewer" if criteria.reviewer else " (no reviewer)"
        self.divider(
            f"goal started · max {snapshot.budget.max_rounds} rounds · {checks} {noun}{tail}"
        )
        first = snapshot.objective.splitlines()[0] if snapshot.objective else ""
        self._block("note", [(row, "note") for row in self._hang(_clip_utf8(first, 200), 2)])

    def goal_round_started(self, round_no: int, max_rounds: int, steering: Any) -> None:
        """Flush the previous block, then the ``goal round k/N`` divider."""
        self.finish_turn()
        self._abandon_goal_live()
        self.divider(f"goal round {round_no}/{max_rounds}")
        entries: list[tuple[str, str]] = []
        for item in steering or ():
            entries.extend((row, "note") for row in self._hang(f"steering applied: {item}", 2))
        if entries:
            self._block("note", entries)

    def goal_check_started(
        self, round_no: int, index: int, total: int, command: str
    ) -> None:
        """Show an in-progress Goal check row on the live page."""
        if self.final_only or not self.visual_thinking or self.on_tool_event is None:
            return
        key = f"goal-check-{round_no}-{index}"
        lead_blank = bool(
            self._emitted and not self._at_blank and self._last_kind != "tool"
        )
        rows = render_goal_check_running(
            index, total, command, width=self.width, style_for=self._style
        )
        chunk = self._compose_with_lead(rows, lead_blank=lead_blank)
        if not chunk:
            return
        self._active_goal_check = (key, index, total, command, lead_blank)
        self._mark_written(chunk)
        self._last_kind = "tool"
        self.on_tool_event("start", key, chunk, chunk)

    def goal_check_result(self, index: int, total: int, outcome: CheckOutcome) -> None:
        """One check row; failures always print, successes honor final-only."""
        active = self._active_goal_check
        self._active_goal_check = None
        if outcome.passed and self.final_only:
            return
        closed_rows, opened_rows = render_goal_check_finished(
            index, total, outcome, width=self.width, style_for=self._style
        )
        live = active is not None and active[1] == index and active[2] == total
        key = active[0] if live else f"goal-check-{index}"
        lead_blank = active[4] if live else False
        self._emit_tool_pair(
            call_id=key,
            kind="tool",
            closed_rows=closed_rows,
            opened_rows=opened_rows,
            live=live,
            lead_blank=lead_blank,
        )

    def goal_review_started(self, round_no: int, model_id: str) -> None:
        """Show an in-progress Goal reviewer row on the live page."""
        del model_id
        if self.final_only or not self.visual_thinking or self.on_tool_event is None:
            return
        key = f"goal-review-{round_no}"
        lead_blank = bool(
            self._emitted and not self._at_blank and self._last_kind != "review"
        )
        rows = render_goal_review_running(style_for=self._style)
        chunk = self._compose_with_lead(rows, lead_blank=lead_blank)
        if not chunk:
            return
        self._active_goal_review = (key, lead_blank)
        self._mark_written(chunk)
        self._last_kind = "review"
        self.on_tool_event("start", key, chunk, chunk)

    def goal_review_verdict(self, round_no: int, verdict: ReviewVerdict) -> None:
        """The compact review verdict; printed in every output mode."""
        active = self._active_goal_review
        self._active_goal_review = None
        closed_rows, opened_rows = render_goal_review_verdict(
            verdict, style_for=self._style
        )
        live = active is not None
        key = active[0] if live else f"goal-review-{round_no}"
        lead_blank = active[1] if live else False
        self._emit_tool_pair(
            call_id=key,
            kind="review",
            closed_rows=closed_rows,
            opened_rows=opened_rows,
            live=live,
            lead_blank=lead_blank,
        )

    def goal_terminal(self, snapshot: GoalSnapshot) -> None:
        """The final divider and the next-step summary; failures stay visible."""
        self._abandon_goal_live()
        status = snapshot.status
        seconds = snapshot.active_elapsed_seconds
        self.divider(
            f"goal {status} · {snapshot.completed_rounds}/{snapshot.budget.max_rounds}"
            f" rounds · {seconds:.0f}s active"
        )
        reason = snapshot.stop_reason
        if status == "achieved":
            row, key = "Goal achieved · All criteria passed", "success"
        elif status == "paused":
            hints = {
                "max_rounds_reached": "extend with /goal resume --max-rounds N",
                "max_duration_reached": "extend with /goal resume --max-duration DUR",
                "max_stalls_reached": "intervene, then /goal resume [note]",
                "reviewer_blocked": "resolve the reviewer's blockers, then /goal resume",
                "steering_pending_at_budget": "extend with /goal resume --max-rounds N",
                "turn_failed": "check the error above, then /goal resume",
                "user_interrupted": "/goal resume continues from here",
                "user_paused": "/goal resume continues from here",
            }
            row = (
                f"goal paused ({reason}); {hints.get(reason, '/goal resume continues')}."
            )
            key = "warning"
        else:
            row = f"goal failed ({reason}); /goal clear removes it."
            key = "error"
        self._block(key, [(row_, key) for row_ in self._hang(row, 2)])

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
                # way they would around a printed one.
                self._thinking_lead = bool(
                    self._emitted and not self._at_blank and self._last_kind != "thinking"
                )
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
        if self.final_only:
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
            if len(self._fence.lines) > self._fence.emitted:
                self._emit_fence(self._fence, close=False)
            return
        self._split_paragraph()

    def _answer_line(self, line: str) -> None:
        if self._fence is not None:
            state = self._fence
            if re.fullmatch(r" {0,3}" + re.escape(state.marker[0]) + r"{3,}\s*", line):
                self._fence = None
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
            self.width,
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
        width = max(1, self.width)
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

    def _show_reply(self, reply: str, files: Any) -> None:
        reply = reply or ""
        # The loop's reply carries only the last model request's text, i.e.
        # everything streamed since the last tool call, so the streamed text
        # is the baseline and the remainder is the unstreamed tail.
        baseline = "" if self.final_only else self._streamed
        if reply.startswith(baseline):
            remainder = reply[len(baseline) :]
            if remainder:
                self._feed_answer(remainder)
            self._flush_answer()
        else:
            self._reset_answer()
            if reply:
                self._feed_answer(reply)
                self._flush_answer()
        self._files_note(files)

    # ---- tools and turn outcome ------------------------------------------------

    def _steer_block(self, items: Any) -> None:
        """One ``↳ steer: …`` block for the injected items (2-space hang)."""
        entries: list[tuple[str | Text, str]] = []
        for item in items:
            text = item.text if isinstance(item, InboxItem) else str(item)
            entries.extend(
                self._anchored_entries(
                    text,
                    indent=2,
                    prefix="↳ steer: ",
                    prefix_key="steer_prefix",
                    body_key="steer",
                )
            )
        self._block("steer", entries)

    def _rolled_back_note(self, count: int, where: str) -> None:
        """Note how many injected steers rolled back with a failed/cancelled turn."""
        if count <= 0:
            return
        text = (
            f"note: {count} mid-turn steer(s) rolled back with {where};"
            " pending items kept."
        )
        self._block("note", [(row, "warning") for row in self._hang(text, 2)])

    def _start_call(self, event: ToolCallStarted) -> None:
        self._close_thinking()
        if self.final_only:
            # Pre-tool text was only narration; drop it unprinted.
            self._reset_answer()
        else:
            self._flush_answer()
        self._streamed = ""
        if event.name in INTERACTIVE_TOOLS and self.on_card is not None:
            self.on_card(event.name, event.arguments if isinstance(event.arguments, dict) else {})
        entry: dict[str, Any] = {
            "name": event.name,
            "arguments": event.arguments,
            "raw_args": event.raw_args,
            "envelope": None,
            "display": None,
            "finished": False,
            "started_at": time.monotonic(),
            "live": False,
            "lead_blank": False,
        }
        self._calls[event.call_id] = entry
        if not self.final_only and self.visual_thinking and self.on_tool_event is not None:
            lead_blank = bool(
                self._emitted and not self._at_blank and self._last_kind != "tool"
            )
            closed_rows, opened_rows = render_tool_running(
                entry, width=self.width, style_for=self._style
            )
            closed = self._compose_with_lead(closed_rows, lead_blank=lead_blank)
            opened = self._compose_with_lead(opened_rows, lead_blank=lead_blank)
            if closed:
                entry["live"] = True
                entry["lead_blank"] = lead_blank
                self._mark_written(closed)
                self._last_kind = "tool"
                self.on_tool_event("start", event.call_id, closed, opened)

    def _finish_call(self, event: ToolCallFinished) -> None:
        entry = self._calls.get(event.call_id)
        if entry is None:
            return
        entry["finished"] = True
        entry["envelope"] = event.result if isinstance(event.result, dict) else None
        entry["display"] = event.display if isinstance(event.display, dict) else None
        failed = is_tool_failure(entry["name"], event.ok, entry["envelope"])
        if self.final_only and not failed:
            return
        duration_ms = event.duration_ms
        if duration_ms is None and isinstance(entry.get("started_at"), float):
            elapsed = int((time.monotonic() - entry["started_at"]) * 1000)
            if elapsed >= DURATION_DISPLAY_MIN_MS:
                duration_ms = elapsed
        closed_rows, opened_rows = render_tool_finished(
            entry,
            ok=event.ok,
            error_code=event.error_code,
            duration_ms=duration_ms,
            width=self.width,
            style_for=self._style,
        )
        self._emit_tool_pair(
            call_id=event.call_id,
            kind="tool",
            closed_rows=closed_rows,
            opened_rows=opened_rows,
            live=bool(entry.get("live")),
            lead_blank=bool(entry.get("lead_blank")),
        )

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

    def _abandon_calls(self) -> None:
        """Print or converge ``cancelled`` rows for calls that never finished."""
        for call_id, entry in self._calls.items():
            if entry["finished"]:
                continue
            entry["finished"] = True
            live = bool(entry.get("live"))
            if self.final_only and not live:
                continue
            rows = render_tool_cancelled(entry, width=self.width, style_for=self._style)
            self._emit_tool_pair(
                call_id=call_id,
                kind="tool",
                closed_rows=rows,
                opened_rows=rows,
                live=live,
                lead_blank=bool(entry.get("lead_blank")),
            )
        self._calls.clear()

    def _abandon_goal_live(self) -> None:
        """Converge any interrupted in-flight Goal check or review row on the page."""
        check = self._active_goal_check
        self._active_goal_check = None
        if check is not None:
            key, index, total, command, lead_blank = check
            rows = render_goal_check_cancelled(
                index, total, command, width=self.width, style_for=self._style
            )
            self._emit_tool_pair(
                call_id=key,
                kind="tool",
                closed_rows=rows,
                opened_rows=rows,
                live=True,
                lead_blank=lead_blank,
            )
        review = self._active_goal_review
        self._active_goal_review = None
        if review is not None:
            key, lead_blank = review
            rows = render_goal_review_cancelled(style_for=self._style)
            self._emit_tool_pair(
                call_id=key,
                kind="review",
                closed_rows=rows,
                opened_rows=rows,
                live=True,
                lead_blank=lead_blank,
            )

    def _error_block(self, code: str, message: str, next_steps: Any) -> None:
        entries = [(row, "error") for row in self._hang(f"error[{code}]: {message}", 2)]
        for step in next_steps or ():
            rows = self._wrap(step, max(1, self.width - 8))
            entries.append(("  next: " + rows[0], "error"))
            entries.extend(("    " + row, "error") for row in rows[1:])
        self._block("error", entries)

    def _files_note(self, files: Any) -> None:
        """One ``files:`` line listing this turn's changes as ``path (change)``."""
        if not files:
            return
        labels = []
        for change in files:
            if isinstance(change, dict):
                labels.append(f"{change.get('path')} ({change.get('change')})")
            else:
                labels.append(f"{change.path} ({change.change})")
        self._block(
            "files",
            [("files: " + ", ".join(labels), "files")],
            suppress_blank=self._last_kind == "text",
        )

    def _reset_turn(self) -> None:
        self._streamed = ""
        self._thinking = ""
        self._reset_answer()
        self._calls = {}
