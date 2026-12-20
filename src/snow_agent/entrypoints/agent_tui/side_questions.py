"""Independent, single-question streams above the main composer."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from time import monotonic
from typing import Any

from rich.text import Text
from textual.widgets import Static

from ...core.agent_runtime import (
    BackgroundCompleted,
    RuntimeEvent,
    RuntimeNote,
    RuntimeOutcome,
    TurnEnded,
    TurnEventObserved,
    TurnStarted,
)
from ...core.errors import SnowError
from ...core.agent_buddies import BuddyConfig
from ...core.agent_events import TurnCancelled, TurnFailed, TurnFinished
from .activity_group import ActivityGroup
from .history_replay import BlockCollector
from .markdown_render import page_width, wrap_styled_cells
from .palette import SNOW_COLORS, default_transcript_palette
from .transcript import TranscriptWriter
from .turn_tail import _rows_text


class SideBlock:
    """A TurnTail block containing the whole exchange, including nested tool groups."""

    def __init__(self, blocks: list[Any], main: TranscriptWriter, *, color: str | None = None, title: str = "") -> None:
        self.blocks = blocks
        self.main = main
        self.color = color
        self.title = title
        self.expanded = main.tool_detail
        self.omitted = 0
        self.height = 0

    @property
    def expandable(self) -> bool:
        return any(b.expandable for b in self.blocks)

    def set_expanded(self, expanded: bool, width: int) -> None:
        self.expanded = expanded
        for block in self.blocks:
            if not self.main.final_only and getattr(block, "concealed", False):
                block.concealed = False
            block.set_expanded(expanded, max(1, width - 2))

    def rich_lines(self, width: int) -> list[Text]:
        inner = max(1, width - 2)
        rows = []
        if self.title:
            heading = Text(self.title, style=self.color or SNOW_COLORS["accent"], no_wrap=True)
            heading.truncate(page_width(width))
            rows.append(heading)
        for block in self.blocks:
            if block.expanded != self.expanded:
                block.set_expanded(self.expanded, inner)
            for line in block.rich_lines(inner):
                for part in wrap_styled_cells(line, page_width(inner)):
                    row = Text().append("┃ " if self.color else "│ ", style=self.color or SNOW_COLORS["accent"])
                    row.append_text(part)
                    row.truncate(page_width(width))
                    rows.append(row)
        self.height = len(rows)
        return rows[self.omitted :]

    def lines(self, width: int) -> list[str]:
        return [line.plain for line in self.rich_lines(width)]

    def commit(self, width: int) -> str:
        return _rows_text(self.rich_lines(width), width)

    def omit_leading_lines(self, count: int) -> bool:
        self.omitted += count
        return self.omitted >= self.height

    def restore_full(self) -> None:
        self.omitted = 0


class SideQuestions:
    """Only active previews live here. Completed blocks join display history once."""

    def __init__(self, app: Any) -> None:
        self.host = app
        self.view = Static("", id="side-questions", markup=False)
        self.view.display = False
        self._height = 0
        self._dirty = False
        self._timer = None
        self.active: dict[asyncio.Task[RuntimeOutcome], tuple[SideBlock, TranscriptWriter]] = {}

    def follow(self, buddy: BuddyConfig, evidence: str) -> None:
        if not self.host._closed and buddy.name.casefold() in self.host._active_buddies:
            self.submit("", evidence, buddy=buddy, automatic=True)

    def submit(
        self, command: str, question: str, *, buddy: BuddyConfig | None = None,
        automatic: bool = False,
    ) -> None:
        host = self.host
        if not automatic:
            host._input.set_draft("")
        palette = default_transcript_palette()
        collector = BlockCollector(palette, clock=monotonic)
        block = SideBlock(collector.blocks, host._writer, color=buddy.color if buddy else None,
                          title=f"✦ {buddy.name}" if buddy else "")
        writer = TranscriptWriter(
            collector.emit, width=max(1, host._writer.width - 2), palette=palette
        )
        collector.attach(writer)
        writer.final_only = host._writer.final_only
        if buddy is None:
            writer.begin_turn(f"{command} {question}".rstrip())
        if not question:
            if buddy is None:
                collector.emit(f"  └ Usage: {command} <question>")
            host._turn_tail.show_independent(block)
            return

        def observe(event: RuntimeEvent) -> Any:
            if isinstance(event, TurnEventObserved):
                return show(event)
            if buddy is not None:
                if isinstance(event, TurnEnded):
                    writer.finish_turn()
                return None
            if isinstance(event, TurnStarted) and event.background_delivery is not None:
                writer.show_background_completed(event.background_delivery)
            elif isinstance(event, BackgroundCompleted):
                writer.show_background_completed(event.delivery)
            elif isinstance(event, RuntimeNote):
                writer.post_line(event.message, event.level)
            elif isinstance(event, TurnEnded):
                writer.finish_turn()
            else:
                return None
            self._dirty = True

        async def show(event: TurnEventObserved) -> None:
            if buddy is not None:
                if isinstance(event.event, TurnFinished):
                    # A Buddy contributes one final answer. Its thoughts,
                    # intermediate narration, tool activity and file notes
                    # stay out of the side panel and display history.
                    await writer.show_event(replace(event.event, files=()))
                    self._dirty = True
                elif isinstance(event.event, (TurnFailed, TurnCancelled)):
                    await writer.show_event(event.event)
                    self._dirty = True
                return
            writer.final_only = host._writer.final_only
            await writer.show_event(event.event)
            self._dirty = True

        try:
            task = (host._chat.runtime.ask_buddy(buddy, question, observe, automatic=automatic)
                    if buddy is not None else host._chat.runtime.ask_side(question, observe))
        except SnowError as err:
            writer.post_line(err.message, "error")
            host._turn_tail.show_independent(block)
            return
        self.active[task] = block, writer
        task.add_done_callback(self._finish)
        if self._timer is None:
            self._timer = host.set_interval(0.08, self._tick)
        self.refresh()

    def _tick(self) -> None:
        # Batch bursts of deltas and advance running tool/think indicators.
        for block, _ in self.active.values():
            for part in block.blocks:
                if isinstance(part, ActivityGroup) and not part.concealed and part.needs_clock():
                    self._dirty |= part.tick()
        if self._dirty:
            self.refresh()

    def _finish(self, task: asyncio.Task[RuntimeOutcome]) -> None:
        block, writer = self.active.pop(task)
        if not self.active and self._timer is not None:
            self._timer.stop()
            self._timer = None
        error = None if task.cancelled() else task.exception()
        host = self.host
        if host._closed or not host._running:
            return
        if task.cancelled():
            writer.post_line("Side question cancelled.", "note")
        elif error is not None:
            writer.post_line("Side question failed.", "error")
        writer.finish_turn()
        self.refresh()
        host._turn_tail.show_independent(block)

    def stop_latest(self) -> bool:
        if not self.active:
            return False
        next(reversed(self.active)).cancel()
        return True

    def refresh(self, *, detail_changed: bool = False) -> None:
        host = self.host
        if not self.active and not self.view.display:
            return
        self._dirty = False
        width = host._writer.width
        limit = max(1, host.size.height // 3)
        rows: list[Text] = []
        for block, writer in reversed(self.active.values()):
            writer.width = max(1, width - 2)
            if detail_changed:
                block.set_expanded(host._writer.tool_detail, width)
            room = limit - len(rows)
            if room <= 0:
                continue
            lines = block.rich_lines(width)
            if len(lines) == 1:
                lines.append(Text("│   Working…", style=SNOW_COLORS["accent"]))
            if len(lines) > room:
                lines = lines[:1] + (lines[1:][-(room - 1) :] if room > 1 else [])
            rows[:0] = lines
        self.view.update(Text("\n").join(rows))
        if len(rows) != self._height:
            self._height = len(rows)
            self.view.styles.height = self._height
            self.view.display = bool(rows)
            host.fit_page()
