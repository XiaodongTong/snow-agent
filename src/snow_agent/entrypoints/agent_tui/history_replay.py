"""Reconstruct structured session blocks from persisted ``ReplayTurn`` history.

Used when resuming a session (``--continue``, ``--session``, ``/resume``) so
``ctrl+o`` can expand or collapse every persisted thinking trace and tool call
directly in the inline terminal buffer.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from ...core.agent_session_store import ReplayTurn
from .activity_group import ActivityGroup
from .thinking_row import ThinkingRow
from .transcript import TranscriptWriter
from .turn_tail import _Text


def _zero_clock() -> float:
    return 0.0


class _HistoryCollector:
    """In-memory sink turning replayed ``TranscriptWriter`` events into live blocks."""

    def __init__(self, palette: Any) -> None:
        self._palette = palette
        self.blocks: list[Any] = []
        self._active_group: ActivityGroup | None = None
        self._open: ThinkingRow | None = None
        self._writer: TranscriptWriter | None = None

    def attach(self, writer: TranscriptWriter) -> None:
        self._writer = writer

    def settle_activity(self) -> None:
        group, self._active_group = self._active_group, None
        self._open = None
        if group is not None:
            group.settle()

    def emit(self, chunk: str) -> None:
        if not chunk.strip():
            return
        self.settle_activity()
        self.blocks.append(_Text(chunk if chunk.endswith("\n") else chunk + "\n"))

    def show_steer(self, message: str, _waiting: str) -> None:
        self.emit(message)

    def handle_thinking(self, kind: str, text: str) -> bool:
        if kind == "drop":
            self._open = None
            group = self._active_group
            if group is not None and group.drop_open_thinking():
                self._active_group = None
                if group in self.blocks:
                    self.blocks.remove(group)
            return False
        if kind == "close":
            row, self._open = self._open, None
            if self._active_group is not None:
                return self._active_group.close_thinking()
            if row is not None:
                row.reel.settle()
            return False
        if kind != "delta":
            return False
        if self._open is None:
            writer = self._writer
            lead = bool(writer is not None and writer.thinking_lead_blank())
            group = self._ensure_active_group(lead_blank=lead)
            self._open = group.ensure_open_thinking()
        self._open.reel.push(text)
        return False

    def handle_tool_activity(
        self, phase: str, call_id: str, closed: str, opened: str, meta: dict[str, Any]
    ) -> None:
        if phase == "start":
            group = self._ensure_active_group(lead_blank=closed.startswith("\n"))
            self._open = None
            group.start_tool(call_id, closed, opened, meta)
            return
        target: ActivityGroup | None = None
        if call_id:
            for block in reversed(self.blocks):
                if isinstance(block, ActivityGroup) and block.owns_call(call_id):
                    target = block
                    break
        if target is None:
            target = self._ensure_active_group(lead_blank=closed.startswith("\n"))
        self._open = None
        target.finish_tool(call_id, closed, opened, meta)

    def handle_tool_event(
        self, phase: str, call_id: str, closed: str, opened: str
    ) -> None:
        self.settle_activity()
        if phase == "start":
            self.blocks.append(_Text(closed, opened, call_id=call_id or None))
            return
        if call_id:
            for block in reversed(self.blocks):
                if getattr(block, "call_id", None) == call_id:
                    block.update(closed, opened)
                    block.call_id = None
                    return
        self.blocks.append(_Text(closed, opened))

    def _ensure_active_group(self, *, lead_blank: bool) -> ActivityGroup:
        if self._active_group is None:
            group = ActivityGroup(False, palette=self._palette, clock=_zero_clock)
            group.lead = lead_blank
            self._active_group = group
            self.blocks.append(group)
        return self._active_group


def build_history_blocks(
    turns: Iterable[ReplayTurn],
    *,
    divider: str | None = None,
    has_prior_output: bool = False,
    width: int = 80,
    palette: Any = None,
) -> list[Any]:
    """Reconstruct structured expandable blocks from persisted ``ReplayTurn``s."""
    collector = _HistoryCollector(palette)
    writer = TranscriptWriter(collector.emit, width=max(1, width), palette=palette)
    if has_prior_output:
        writer._emitted = True
        writer._at_blank = False
        writer._last_kind = "banner"
    collector.attach(writer)
    writer.visual_thinking = True
    writer.on_thinking = collector.handle_thinking
    writer.on_tool_activity = collector.handle_tool_activity
    writer.on_tool_event = collector.handle_tool_event
    writer.on_activity_settle = collector.settle_activity
    writer.on_steer_row = collector.show_steer
    if divider:
        writer.divider(divider)
    for turn in turns:
        writer._replay_history_turn(turn)
    collector.settle_activity()
    return collector.blocks


__all__ = ["build_history_blocks"]
