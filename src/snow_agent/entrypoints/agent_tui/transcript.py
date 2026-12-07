"""Inline transcript: turn events rendered as append-only text chunks.

The inline TUI never owns the screen: finalized lines go into the terminal's
normal buffer and the terminal's own scrollback handles scrolling. This module
is the presentation layer for that; it consumes the same turn events as the
widget view and hands newline-terminated chunks to an injected ``emit``
callable. One public call produces one ``emit`` chunk where practical (the
terminal path clears and redraws its live region around every chunk), a
``TranscriptPalette`` turns lines into SGR-styled output, and nothing here
depends on Textual or the App.

``TranscriptWriter`` orchestrates a turn: it dispatches each loop event in
order, settling the narration before a tool row and flushing everything on
finish. The blocks themselves live in one module per family, each extending
the emission core and never importing another family:

- ``transcript_blocks``: the emission core and the session-level blocks.
- ``transcript_narration``: thinking segments and the streamed answer.
- ``transcript_tools``: tool rows, Steer blocks, error and files notes.
- ``transcript_goal``: the Goal-loop dividers and live check / review rows.
"""

from __future__ import annotations

from typing import Any

from ...core.agent_events import (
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
from .palette import TranscriptPalette as TranscriptPalette
from .tool_render import TOOL_DETAIL_DISPLAY_BYTES as TOOL_DETAIL_DISPLAY_BYTES
from .tool_render import TOOL_RESULT_DISPLAY_BYTES as TOOL_RESULT_DISPLAY_BYTES
from .tool_render import render_background_cancelled
from .transcript_blocks import _BlockEmitter
from .transcript_goal import _GoalBlocks
from .transcript_narration import _NarrationBlocks
from .transcript_tools import _ToolBlocks


class TranscriptWriter(_GoalBlocks, _ToolBlocks, _NarrationBlocks, _BlockEmitter):
    """Renders turn events into newline-terminated chunks via ``emit``.

    ``width`` is the terminal column count used for wrapping; ``final_only``
    hides process content (thinking / tool rows / interim narration) and
    streams only the final answer plus errors; ``tool_detail`` appends each
    tool row's args / result block. All three are plain writable attributes
    and apply to later output only.
    """

    def reset_screen(self) -> None:
        """The transcript starts over: the next block opens a new first screen."""
        self._last_kind = None
        self._emitted = False
        self._at_blank = True
        self._printed_bg_ids.clear()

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
            # Pre-tool text was only narration: normal mode keeps it, final-only
            # drops it unprinted. The tool family then starts the row.
            self._close_thinking()
            self._drop_or_flush_answer()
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

    def _reset_turn(self) -> None:
        self._reset_narration()
        self._reset_calls()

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
