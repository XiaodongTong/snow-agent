"""Independent, single-question streams above the main composer."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from time import monotonic
from typing import Any

from rich.text import Text
from textual.widgets import Static

from ...core.agent_buddies import BuddyConfig
from ...core.agent_events import (
    ModelRecoveryWait,
    TextDelta,
    ThinkingDelta,
    ToolCallFinished,
    ToolCallStarted,
    TransportRetry,
    TurnCancelled,
    TurnFailed,
    TurnFinished,
)
from ...core.agent_recovery import Recovery
from ...core.agent_runtime import (
    BackgroundCompleted,
    RuntimeEvent,
    RuntimeNote,
    RuntimeOutcome,
    TaskCompleted,
    TurnEnded,
    TurnEventObserved,
    TurnStarted,
)
from ...core.errors import SnowError
from .activity_group import (
    _SPINNER_FRAMES,
    _SPINNER_TICK_SECONDS,
    ActivityGroup,
    _tool_category,
)
from .history_replay import BlockCollector
from .markdown_render import page_width, wrap_styled_cells
from .palette import SNOW_COLORS, default_transcript_palette
from .tool_render import format_duration
from .transcript import TranscriptWriter
from .turn_tail import _rows_text

#: What a Buddy is doing, by tool category. The status line names the kind of
#: step only, never the call.
_TOOL_PHASES: dict[str, str] = {
    "search": "searching",
    "read": "reading",
    "edit": "editing",
    "bash": "running",
    "subagent": "delegating",
}


class BuddyProgress:
    """The one status line of a running Buddy: spinner, elapsed time and phase.

    It holds the phase, the clock and the ids of the calls in flight. What the
    Buddy reads, thinks or says never enters it.
    """

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._started_at = clock()
        self._phase = "thinking"
        self._in_flight: set[str] = set()
        self._recovery: Recovery | None = None
        self._line = ""
        self.tick()

    def observe(self, event: RuntimeEvent) -> bool:
        """Fold one event into the phase; True when the phase or the wait changed."""
        before = self._phase, self._recovery
        self._fold(event)
        return (self._phase, self._recovery) != before

    def _fold(self, event: RuntimeEvent) -> None:
        if isinstance(event, TurnStarted):
            # A background delivery opens a new turn after a finished one.
            self._in_flight.clear()
            self._phase, self._recovery = "thinking", None
            return
        if not isinstance(event, TurnEventObserved):
            return
        inner = event.event
        if isinstance(inner, ToolCallStarted):
            self._in_flight.add(inner.call_id)
            self._phase = _TOOL_PHASES.get(_tool_category(inner.name), "working")
        elif isinstance(inner, ToolCallFinished):
            self._in_flight.discard(inner.call_id)
            if not self._in_flight:
                # The next model request is on its way.
                self._phase = "thinking"
        elif isinstance(inner, ModelRecoveryWait):
            # No recovery means the request has just resumed.
            self._recovery = inner.recovery
            if inner.recovery is None:
                self._phase = "thinking"
        elif isinstance(inner, TextDelta):
            self._phase = "answering"
        elif isinstance(inner, (ThinkingDelta, TransportRetry)):
            self._phase = "thinking"

    def tick(self) -> bool:
        """Advance the spinner and the clock; True when the line changed."""
        elapsed = max(0.0, self._clock() - self._started_at)
        frame = _SPINNER_FRAMES[int(elapsed / _SPINNER_TICK_SECONDS) % len(_SPINNER_FRAMES)]
        line = f"{frame} {format_duration(int(elapsed * 1000), always=True)}"
        if self._recovery is None:
            line += f" · {self._phase}"
        else:
            reason, deadline = self._recovery.reason, self._recovery.deadline
            # The deadline leads: on a narrow page the reason is what gets cut.
            line += f" · retry at {deadline} · {reason}" if deadline else f" · {reason}"
        if line == self._line:
            return False
        self._line = line
        return True

    def line(self, width: int) -> Text:
        status = Text("│   ", style=SNOW_COLORS["accent"])
        status.append(self._line, style=SNOW_COLORS["accent"])
        status.truncate(page_width(width))
        return status


class SideBlock:
    """A TurnTail block containing the whole exchange, including nested tool groups."""

    def __init__(
        self, blocks: list[Any], main: TranscriptWriter, *,
        color: str | None = None, title: str = "", progress: BuddyProgress | None = None,
    ) -> None:
        self.blocks = blocks
        self.main = main
        self.color = color
        self.title = title
        self.progress = progress
        self.expanded = main.tool_detail
        self.omitted = 0
        self.height = 0
        self.prepared: tuple[int, list[Text], str] | None = None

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
        if self.prepared is not None:
            if self.prepared[0] == width:
                return self.prepared[1][self.omitted :]
            self.prepared = None  # Reflow also changes the height used for scrollback.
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
                    row = Text().append(
                        "┃ " if self.color else "│ ", style=self.color or SNOW_COLORS["accent"],
                    )
                    row.append_text(part)
                    row.truncate(page_width(width))
                    rows.append(row)
        self.height = len(rows)
        return rows[self.omitted :]

    def lines(self, width: int) -> list[str]:
        return [line.plain for line in self.rich_lines(width)]

    def commit(self, width: int) -> str:
        if not self.omitted and self.prepared is not None and self.prepared[0] == width:
            text = self.prepared[2]
            self.prepared = None
            return text
        return _rows_text(self.rich_lines(width), width)

    def omit_leading_lines(self, count: int) -> bool:
        self.omitted += count
        return self.omitted >= self.height

    def restore_full(self) -> None:
        self.omitted = 0


def _render_buddy_reply(
    width: int, title: str, color: str | None, prompt: str, reply: str,
) -> SideBlock:
    """Prepare immutable answer content without touching live widgets or the draft."""
    palette = default_transcript_palette()
    collector = BlockCollector(palette)
    writer = TranscriptWriter(collector.emit, width=max(1, width - 2), palette=palette)
    collector.attach(writer)
    if prompt:
        writer.begin_turn(prompt)
    writer._show_event(TurnFinished(reply, ()))
    writer.finish_turn()
    answer = SideBlock(collector.blocks, writer, color=color, title=title)
    rows = answer.rich_lines(width)
    answer.prepared = width, rows, _rows_text(rows, width)
    return answer


class SideQuestions:
    """Only active previews live here. Completed blocks join display history once."""

    def __init__(self, app: Any) -> None:
        self.host = app
        self.view = Static("", id="side-questions", markup=False)
        self.view.display = False
        self._height = 0
        self._dirty = False
        self._timer = None
        self._clock = monotonic
        self.active: dict[asyncio.Task[RuntimeOutcome], tuple[SideBlock, TranscriptWriter]] = {}

    def follow(self, buddy: BuddyConfig, evidence: str) -> None:
        if not self.host._closed and buddy.name.casefold() in self.host._active_buddies:
            self.submit("", evidence, buddy=buddy, automatic=True)

    def join(self, key, buddy, question, automatic):
        self.submit("/btw", question, buddy=buddy, automatic=automatic, subscription=key)

    def submit(
        self, command: str, question: str, *, buddy: BuddyConfig | None = None,
        automatic: bool = False, subscription: str | None = None,
    ) -> None:
        host = self.host
        if not automatic and not subscription:
            host._input.set_draft("")
        palette = default_transcript_palette()
        collector = BlockCollector(palette, clock=monotonic)
        progress = BuddyProgress(self._clock) if buddy is not None else None
        block = SideBlock(collector.blocks, host._writer, color=buddy.color if buddy else None,
                          title=f"✦ {buddy.name}" if buddy else "", progress=progress)
        writer = TranscriptWriter(
            collector.emit, width=max(1, host._writer.width - 2), palette=palette
        )
        collector.attach(writer)
        writer.final_only = host._writer.final_only
        if buddy is None:
            writer.begin_turn(f"{command} {question}".rstrip())
        if not question and not automatic:
            if buddy is None:
                collector.emit(f"  └ Usage: {command} <question>")
            host._turn_tail.show_independent(block)
            return

        async def answer(prompt: str, reply: str) -> None:
            rendered = await asyncio.to_thread(
                _render_buddy_reply, host._writer.width, block.title, block.color, prompt, reply,
            )
            block.blocks = rendered.blocks
            block.height = rendered.height
            block.prepared = rendered.prepared

        def observe(event: RuntimeEvent) -> Any:
            if buddy is not None:
                # A Bash delivery can start another turn after TurnFinished.
                # Only the completed question has the final answer.
                if isinstance(event, TaskCompleted):
                    outcome = event.outcome
                    error = outcome.error
                    if outcome.ok:
                        prompt = "" if automatic else f"/ask {buddy.name} {question}"
                        return answer(prompt, outcome.reply)
                    if error is not None and error.code != "turn_cancelled":
                        return writer.show_event(
                            TurnFailed(error.code, error.message, error.next_steps, ())
                        )
                    return writer.show_event(TurnCancelled(()))
                # While it runs, only where the Buddy is gets a line, never what it reads or says.
                if progress is not None:
                    self._dirty |= progress.observe(event)
                return None
            if isinstance(event, TurnEventObserved):
                return show(event)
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
            writer.final_only = host._writer.final_only
            await writer.show_event(event.event)
            self._dirty = True

        try:
            runtime = host._chat.runtime
            if subscription:
                task = runtime.join_side(subscription, observe)
            elif buddy is not None:
                task = runtime.ask_buddy(buddy, question, observe, automatic=automatic)
            else:
                task = runtime.ask_side(question, observe)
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
        # Batch bursts of deltas and advance running tool/think indicators and Buddy status lines.
        for block, _ in self.active.values():
            if block.progress is not None and block.progress.tick():
                self._dirty = True
            for part in block.blocks:
                if isinstance(part, ActivityGroup) and not part.concealed and part.needs_clock():
                    self._dirty |= part.tick()
        if self._dirty:
            self.refresh()

    def detach(self) -> None:
        for task in self.active:
            task.remove_done_callback(self._finish)
        self.active.clear()
        if self._timer is not None:
            self._timer.stop()
            self._timer = None
        self.refresh()

    def _finish(self, task: asyncio.Task[RuntimeOutcome]) -> None:
        pair = self.active.pop(task, None)
        if pair is None:  # Detached while the completion callback was queued.
            return
        block, writer = pair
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
                if block.progress is None:
                    lines.append(Text("│   Working…", style=SNOW_COLORS["accent"]))
                else:
                    lines.append(block.progress.line(width))
            if len(lines) > room:
                lines = lines[:1] + (lines[1:][-(room - 1) :] if room > 1 else [])
            rows[:0] = lines
        self.view.update(Text("\n").join(rows))
        if len(rows) != self._height:
            self._height = len(rows)
            self.view.styles.height = self._height
            self.view.display = bool(rows)
            host.fit_page()
