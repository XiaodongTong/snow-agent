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

import json
import re
from collections import defaultdict, deque
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from ...core.agent_background import BG_COMPLETED_HEADER_PREFIX, BG_ORPHANED_HEADER_PREFIX
from ...core.agent_events import (
    BackgroundNotificationDelivered,
    CompactionProgress,
    ModelRecoveryWait,
    SteerInjected,
    TextDelta,
    ThinkingDelta,
    ToolCallFinished,
    ToolCallStarted,
    TransportRetry,
    TurnCancelled,
    TurnEvent,
    TurnFailed,
    TurnFinished,
    UsageUpdated,
)
from ...core.agent_inbox import InboxItem
from ...core.agent_plan import PLAN_TOOL
from ...core.agent_response import continued_reply
from ...core.agent_session_store import ReplayTurn
from ...core.agent_tools import FileChange
from ...core.agent_unfinished import UnfinishedTurn
from ...core.model_messages import TextPart, ThinkingPart, ToolCallPart, ToolResultPart
from .palette import TranscriptPalette as TranscriptPalette
from .tool_render import TOOL_DETAIL_DISPLAY_BYTES as TOOL_DETAIL_DISPLAY_BYTES
from .tool_render import TOOL_RESULT_DISPLAY_BYTES as TOOL_RESULT_DISPLAY_BYTES
from .tool_render import format_duration, render_background_cancelled
from .transcript_blocks import _BlockEmitter
from .transcript_goal import _GoalBlocks
from .transcript_narration import _NarrationBlocks
from .transcript_tools import _ToolBlocks

# A saved transcript may carry colors and emphasis. Replay only SGR escapes.
_TRANSCRIPT_SGR = re.compile(r"(\x1b\[[0-9;]*m)")
_LINK_WRAPPER = re.compile(r"\x1b\]8;[^\x1b\x07\n]*(?:\x1b\\|\x07)")
_TERMINAL_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
# A Goal's final round is followed by its separate overall status.
_TIME_FOOTER = re.compile(
    r"^Total time: (?:<1s|(?:\d+h )?(?:\d+m )?\d+s|\d+h \d+m)"
    r"(?=\s*(?:\Z|(?:── )?goal (?:achieved|paused|failed) ·))",
    re.MULTILINE,
)


def _safe_transcript(text: str) -> str:
    pieces = _TRANSCRIPT_SGR.split(_LINK_WRAPPER.sub("", text))
    pieces[::2] = (_TERMINAL_CONTROLS.sub("", piece) for piece in pieces[::2])
    return "".join(pieces)


def _tool_result(part: ToolResultPart) -> dict[str, Any] | None:
    try:
        value = json.loads(part.content)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


@dataclass(frozen=True)
class UnfinishedReplay(ReplayTurn):
    """One display-only turn shared by initial playback and detail redraw."""

    reason: str = "interrupted"

    @classmethod
    def from_record(cls, record: UnfinishedTurn) -> UnfinishedReplay:
        reason = {
            "running": "interrupted",
            "limit_cancelled": "cancelled after a model limit",
        }.get(record.state, record.state)
        if record.error_code:
            reason += f" [{record.error_code}]"
        files = tuple({"path": f.path, "change": f.change} for f in record.request.files)
        return cls(
            record.request.messages, files, None, reason=reason,
            files_incomplete=record.request.files_incomplete,
        )


def replay_groups(turns: Iterable[ReplayTurn]):
    """Pair replies completed mid-turn with the main messages being displayed."""
    pending = []
    for turn in turns:
        if turn.buddy and turn.buddy.inline_position:
            pending.append(turn)
            continue
        yield turn, pending
        pending = []
    for turn in pending:
        yield turn, ()


class TranscriptWriter(_GoalBlocks, _ToolBlocks, _NarrationBlocks, _BlockEmitter):
    """Renders turn events into newline-terminated chunks via ``emit``.

    ``width`` is the terminal column count; rows are rendered to
    ``row_width``, one column short while the live page holds them, so the
    page shows each row as rendered. ``final_only`` hides process content
    (thinking / tool rows / interim narration) and streams only the final
    answer plus errors; on the live page the hidden thinking and tool calls
    are still recorded concealed, so ``ctrl+o`` shows them once final-only is
    off. ``tool_detail`` appends each tool row's args / result block. All three
    are plain writable attributes and apply to later output only.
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
        self._show_event(event)

    def show_total_time(self, elapsed: float) -> None:
        """Keep the completed turn's elapsed time visible in every view."""
        seconds = int(elapsed)
        if seconds < 60:
            duration = f"{seconds}s" if seconds else "<1s"
        else:
            duration = format_duration(seconds * 1000)
        self.post_line(f"Total time: {duration}", "note")

    def settle_steers(self) -> None:
        """Show injected steers as regular user messages on the live page."""
        if self.on_steer_settled is not None:
            self.on_steer_settled()

    def _show_event(self, event: TurnEvent) -> None:
        if isinstance(event, CompactionProgress):
            self.post_line(event.message, "error" if event.status == "failed" else "note")
            return
        if isinstance(event, UsageUpdated):
            # Per-request usage updates only feed the status bar and /usage;
            # printing them here would spam the append-only scrollback.
            return
        if isinstance(event, ThinkingDelta):
            # The live page records the segment even when final-only hides it.
            if not self.final_only or self._records_hidden_activity:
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
            if event.name == PLAN_TOOL and isinstance(event.arguments, dict):
                self.show_plan(str(event.arguments.get("plan") or ""))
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
            self._text_emitted = False
            self._steer_block(event.items)
        elif isinstance(event, BackgroundNotificationDelivered):
            self._close_thinking()
            self._drop_or_flush_answer()
            for notif in event.notifications:
                self.show_background_completed(notif)
        elif isinstance(event, TransportRetry):
            self._discard_incomplete_stream()
        elif isinstance(event, ModelRecoveryWait) and event.recovery is not None:
            self._close_thinking()
            self._drop_or_flush_answer()
            self._block("note", [(
                f"{event.recovery.reason} · retry at {event.recovery.deadline}", "note"
            )])
        elif isinstance(event, TurnFinished):
            self._close_thinking()
            self._settle_activity()
            self._show_reply(event.reply, event.files)
        elif isinstance(event, TurnFailed):
            self._close_thinking()
            self._drop_or_flush_answer()
            self._abandon_calls()
            self._settle_activity()
            self._error_block(event.code, event.message, event.next_steps)
            self._rolled_back_note(len(event.rolled_back_steers), "the failed turn")
            self._files_note(event.files)
        elif isinstance(event, TurnCancelled):
            self._close_thinking()
            self._drop_or_flush_answer()
            self._abandon_calls()
            self._settle_activity()
            for info in event.terminated_background:
                rows = render_background_cancelled(
                    info, width=self.row_width, style_for=self._style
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

        if isinstance(event, (TurnFinished, TurnFailed, TurnCancelled)):
            if event.files and event.files_incomplete:
                self.post_line("File list may be incomplete.", "note")

    def finish_turn(self) -> None:
        """End the turn: flush pending text and in-flight calls, reset state.

        Safe to call at any point, including when no turn is active; a second
        call emits nothing.
        """
        self._close_thinking()
        self._flush_answer()
        self.settle_steers()
        self._abandon_calls()
        self._settle_activity()
        self._reset_turn()

    def replay_session(
        self,
        session_id: str,
        turns: Iterable[ReplayTurn],
        *,
        total_turns: int,
        model_id: str,
        divider: str | None = None,
    ) -> None:
        """Append the complete saved chat to the terminal's scrollback."""
        self.divider(divider or f"resumed {session_id} · {total_turns} turns · {model_id}")
        chunks: list[str] = []
        renderer = TranscriptWriter(chunks.append, width=self.width, palette=self._palette)
        for turn, inline in replay_groups(turns):
            if turn.transcript is None or inline:
                if not renderer._emitted:
                    chunks.append("\n")
                renderer._replay_history_turn(turn, inline)
            else:
                chunk = turn.transcript
                if chunk:
                    chunks.append(chunk)
                    renderer._mark_written(chunk)
        if chunks:
            self._write(_safe_transcript("".join(chunks)))
            self._last_kind = "replay"

    def _replay_history_turn(
        self, turn: ReplayTurn, inline: Iterable[ReplayTurn] = (),
    ) -> None:
        """Render older and CLI-created turns from their full neutral messages."""
        if turn.buddy is not None:
            # Forks also have neutral messages. Their private tools and automatic
            # prompts must stay out of both the initial replay and detail redraws.
            buddy = turn.buddy
            if buddy.question is not None:
                self.begin_turn(f"/ask {buddy.name} {buddy.question}")
            self._block("text", [(f"✦ {buddy.name}", "user_prefix")], force_blank=True)
            self._show_event(TurnFinished(buddy.reply, ()))
            self.finish_turn()
            return
        # Call IDs can recur in a later model request within the same turn.
        results: dict[str, deque[ToolResultPart]] = defaultdict(deque)
        for message in turn.messages:
            for part in message.parts:
                if isinstance(part, ToolResultPart):
                    results[part.call_id].append(part)
        started = False
        reply = ""
        positions = defaultdict(list)
        for item in inline:
            positions[item.buddy.inline_position].append(item)
        for index, message in enumerate(turn.messages):
            for item in positions.get(index, ()):
                self._replay_history_turn(item)
            if message.role == "user":
                body = message.display_text()
                if body.startswith(BG_ORPHANED_HEADER_PREFIX):
                    continue
                if (
                    message.progress and message.progress.deliveries
                    and body.startswith(BG_COMPLETED_HEADER_PREFIX)
                ):
                    # A delivered tool result occupies a user message in model history.
                    self._close_thinking()
                    self._flush_answer()
                    self._settle_activity()
                    self.post_line(body.partition("\n")[2], "note")
                    started = True
                    continue
                command, separator, _ = body.partition('\n\nSkill "')
                if separator and command.startswith("/"):
                    body = command
                if not started:
                    self.begin_turn(body)
                    started = True
                else:
                    self._show_event(SteerInjected((InboxItem(index, body, "steer"),)))
            elif message.role == "assistant":
                reply = "".join(part.text for part in message.parts if isinstance(part, TextPart))
                for part in message.parts:
                    if isinstance(part, ThinkingPart):
                        self._show_event(ThinkingDelta(part.thinking))
                    elif isinstance(part, TextPart):
                        self._show_event(TextDelta(part.text))
                    elif isinstance(part, ToolCallPart):
                        matches = results[part.call_id]
                        result = _tool_result(matches.popleft()) if matches else None
                        self._replay_tool(part, result)
        files = tuple(FileChange(item["path"], item["change"]) for item in turn.files)
        if isinstance(turn, UnfinishedReplay):
            self._close_thinking()
            self._flush_answer()
            self._settle_activity()
            self._files_note(files)
            self.post_line(f"Turn {turn.reason} · not committed.", "note")
        elif turn.messages and turn.messages[-1].role == "tool":
            # A saved partial turn has paired tools but no final answer.
            self._show_event(TurnFailed("incomplete_turn", "No final answer recorded.", (), files))
        else:
            self._show_event(TurnFinished(continued_reply(turn.messages, reply), files))
        if files and turn.files_incomplete:
            self.post_line("File list may be incomplete.", "note")
        # Detail redraw rebuilds messages, but timing belongs only to the transcript.
        if turn.transcript and "Total time: " in turn.transcript:
            footer = _TIME_FOOTER.search(_TRANSCRIPT_SGR.sub("", turn.transcript))
            if footer:
                self.post_line(footer.group(), "note")
        self.finish_turn()

    def _replay_tool(self, call: ToolCallPart, result: dict[str, Any] | None) -> None:
        raw_args = call.raw_args if call.arguments is None else None
        self._show_event(ToolCallStarted(call.name, call.call_id, call.arguments, raw_args))
        if result is None:
            self._abandon_calls()
            return
        error = result.get("error")
        code = error.get("code") if isinstance(error, dict) else None
        self._show_event(
            ToolCallFinished(call.name, call.call_id, bool(result.get("ok")), code, result, 0)
        )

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
        # Consecutive answer fragments share one streamed baseline.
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
