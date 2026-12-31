"""The live page: the newest blocks of the conversation, in order, above the input.

Blocks stay here while they fit the terminal, so the tool-detail switch can
re-render every thinking and tool row still on screen. Once the page is full
the oldest blocks move into the terminal scrollback, where lines are final;
everything left follows when the chat exits.

A group final-only hides (``ActivityGroup.concealed``) is recorded like any
other: the history and the saved turn hold it, so the tool-detail switch can
show it once final-only is off. Until then it takes no room on the page and
prints nothing when it leaves.

A block shows the rows its text prints, blank separators included: the page
fills the terminal up to its last row, so printing a block's text above the
region scrolls the terminal whenever the page gives up fewer rows than were
printed, and the rows pushed off the top would be printed a second time when
they leave the page.

One widget shows the whole page and its content is rebuilt whenever a block
arrives, grows or changes shape. Textual lays a widget out only after it
processed the widget's mount, which is never within the burst that streams a
reply. Rebuilt content is measured at once, so the page on screen always
matches the blocks held, and a block's text is printed after the page gave up
its rows.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from io import StringIO
from typing import Any

from rich.console import Console
from rich.text import Text
from textual.widget import Widget
from textual.widgets import Static

from .activity_group import _SPINNER_FRAMES, _SPINNER_TICK_SECONDS, ActivityGroup
from .markdown_render import page_width, wrap_styled_cells
from .thinking_row import ThinkingRow
from .tool_render import TOOL_RUNNING_MARK

_TICK_SECONDS = 0.04


def _cut_leading_lines(text: str, count: int) -> str:
    """Drop the first ``count`` lines of a newline-terminated chunk."""
    if count <= 0 or not text:
        return text
    newline = text.endswith("\n")
    parts = text.split("\n")
    if newline and parts and parts[-1] == "":
        parts.pop()
    if count >= len(parts):
        return ""
    kept = parts[count:]
    return "\n".join(kept) + "\n"


def _rich_rows(chunk: str) -> list[Text]:
    """The styled rows a newline-terminated chunk prints, preserving SGR and blanks."""
    raw_rows = chunk.split("\n")
    if raw_rows and raw_rows[-1] == "":
        raw_rows.pop()
    return [Text.from_ansi(row) if row else Text("") for row in raw_rows]


def _rows_text(rows: list[Text], width: int) -> str:
    """Styled rows as the scrollback keeps them, each closed by a newline."""
    if not any(row.spans or row.style for row in rows):
        return "".join(row.plain + "\n" for row in rows)
    console = Console(
        file=StringIO(), width=max(1, width), height=1, force_terminal=True,
        color_system="truecolor",
    )
    for row in rows:
        console.print(row, end="\n", overflow="ignore", crop=False)
    return console.file.getvalue()


class _Text:
    """A transcript chunk, or a tool row in its two shapes, as styled rows.

    A row started with a ``call_id`` is a call still running (a Goal check or
    review): on the page its running mark turns with the page spinner until
    the call settles the row.
    """

    thinking = False

    def __init__(
        self, closed: str, opened: str | None = None, *, call_id: str | None = None,
        waiting: str | None = None,
    ) -> None:
        self.call_id = call_id
        self.expanded = False
        self.waiting = _rich_rows(waiting) if waiting is not None else None
        self.clock: Callable[[], float] = time.monotonic
        self.running_since = self.clock() if call_id else 0.0
        self._omitted = False
        self._full_shapes: tuple[str, str] = ("", "")
        self._full_opened_rows: list[Text] = []
        #: Width at which the page last showed a folded row of this block.
        self._folded_at: int | None = None
        self.update(closed, opened)

    def update(self, closed: str, opened: str | None = None) -> None:
        """Replace both compact and expanded shapes in place."""
        opened_text = opened if opened is not None else closed
        self._shapes = (closed, opened_text)
        self._full_shapes = (closed, opened_text)
        opened_rows = _rich_rows(opened_text)
        self._rich_rows = (_rich_rows(closed), opened_rows)
        self._full_opened_rows = opened_rows
        self._omitted = False

    def update_full(self, closed: str, opened: str | None = None) -> None:
        """Replace the full shapes for future detail redraws without touching an omitted slice."""
        opened_text = opened if opened is not None else closed
        self._full_shapes = (closed, opened_text)
        self._full_opened_rows = _rich_rows(opened_text)

    @property
    def expandable(self) -> bool:
        return self._full_shapes[0] != self._full_shapes[1]

    def _running_head(self) -> int | None:
        """Index of the row carrying the running mark; ``None`` when the row is
        not a running call (settled, or its mark already left the page)."""
        if not self.call_id:
            return None
        rows = self.waiting if self.waiting is not None else self._rich_rows[int(self.expanded)]
        for index, row in enumerate(rows):
            if not row.plain:
                continue  # the leading blank separator of the block
            return index if row.plain.startswith(TOOL_RUNNING_MARK) else None
        return None

    @property
    def spinning(self) -> bool:
        """Whether the shape shown is a running call still on its running mark."""
        return self._running_head() is not None

    def _shown_rows(self) -> list[Text]:
        """The rows of the shown shape, the running mark replaced by its frame."""
        rows = self.waiting if self.waiting is not None else self._rich_rows[int(self.expanded)]
        head_at = self._running_head()
        if head_at is None:
            return rows
        # Keep the cached ANSI styles and never replace marks in arguments or output.
        head = rows[head_at].copy()
        elapsed = max(0.0, self.clock() - self.running_since)
        frame = _SPINNER_FRAMES[int(elapsed / _SPINNER_TICK_SECONDS) % len(_SPINNER_FRAMES)]
        head.plain = frame + head.plain[1:]
        return [*rows[:head_at], head, *rows[head_at + 1 :]]

    def rich_lines(self, width: int) -> list[Text]:
        """Styled rows the block takes on the page, folded when narrower.

        Rows are rendered to the page width, so only a block from a wider
        terminal folds. The fold stays before the reserved last cell, just
        like the live renderer: otherwise the glyph in that cell is cropped
        from every full row.
        """
        rows = self._shown_rows()
        folded = [row for line in rows for row in wrap_styled_cells(line, page_width(width))]
        self._folded_at = width if len(folded) > len(rows) else None
        return folded

    def lines(self, width: int) -> list[str]:
        """Plain rows the block takes on the page, matching ``rich_lines`` 1-to-1."""
        return [row.plain for row in self.rich_lines(width)]

    def commit(self, width: int) -> str:
        """The scrollback text, in the shape shown.

        Rows the page showed as rendered are the chunk itself. A row the page
        folded keeps that fold in the scrollback and in the saved transcript,
        so a line never breaks in one place live and in another afterwards.
        """
        if self.spinning:
            # A row still running leaves the page with the frame it showed.
            return _rows_text(self.rich_lines(width), width)
        text = self._shapes[int(self.expanded)]
        text = text if text.endswith("\n") else text + "\n"
        if width != self._folded_at:
            return text
        rows = self._rich_rows[int(self.expanded)]
        folded = [row for line in rows for row in wrap_styled_cells(line, page_width(width))]
        return text if len(folded) == len(rows) else _rows_text(folded, width)

    def omit_leading_lines(self, count: int) -> bool:
        """Drop ``count`` leading source lines the terminal already scrolled off.

        Returns True when the shown shape is empty and the block can be removed.
        """
        if count <= 0:
            return False
        closed, opened = self._shapes
        cut_closed = _cut_leading_lines(closed, count)
        cut_opened = _cut_leading_lines(opened, count)
        self._shapes = (cut_closed, cut_opened)
        self._rich_rows = (_rich_rows(cut_closed), _rich_rows(cut_opened))
        self._omitted = True
        if self.waiting is not None:
            self.waiting = self.waiting[count:]
        shown = self._shapes[int(self.expanded)]
        return not shown.strip()

    def restore_full(self) -> None:
        """Restore any lines omitted during a resize reflow."""
        if not self._omitted:
            return
        closed, opened = self._full_shapes
        self._shapes = (closed, opened)
        self._rich_rows = (_rich_rows(closed), self._full_opened_rows)
        self._omitted = False

    def set_expanded(self, expanded: bool, width: int) -> None:
        del width
        self.expanded = expanded


class TurnTranscript:
    """Rendered text and any rows of this turn that still live on the page."""

    def __init__(self, width: Callable[[], int]) -> None:
        self.chunks: list[str | _Text | ThinkingRow | ActivityGroup] = []
        self.save: Callable[[str], None] | None = None
        self._width = width

    def render(self) -> str:
        width = self._width()
        return "".join(
            chunk if isinstance(chunk, str) else chunk.commit(width) for chunk in self.chunks
        )


class TurnTail(Static):
    """The newest blocks of the conversation that are still on the page."""

    DEFAULT_CSS = """
    TurnTail {
        height: auto;
        background: transparent;
    }
    """

    def __init__(
        self, printer: Any, budget: Any, theme: Any = None, after_change: Any = None,
        *, redraw_session: Callable[[], None] | None = None,
    ) -> None:
        super().__init__("", markup=False, id="turn-tail")
        self._printer = printer
        self._redraw_session = redraw_session
        # Rows the page may hold, asked for on every trim: the other live
        # rows grow and shrink while the chat runs.
        self._budget = budget
        self._theme = theme
        # Called (deferred, after the next refresh) whenever the page's shape
        # changed, so the host can keep the terminal cursor on the input row.
        self._after_change = after_change
        self._writer: Any = None
        # Blocks still on the page, in order; the open activity group is one of them.
        self._blocks: list[Any] = []
        # Complete session blocks in chronological order (banner, resumed turns,
        # live turns), retained after eviction/flush so ctrl+o can re-render the
        # full conversation expanded or collapsed directly in native scrollback.
        self._history: list[Any] = []
        self._banner: _Text | None = None
        self._fixed_prefix = 0
        self._recording_history = True
        self._active_group: ActivityGroup | None = None
        self._open: ThinkingRow | None = None
        self._lines = 0
        self._width_used = 0
        self._timer: Any = None
        # Retain evictions as blocks until the driver accounts for the prefix
        # that the terminal itself reflowed into scrollback during a drag.
        self._block_ends: tuple[int, ...] = ()
        self._defer_overflow = False
        self._deferred_overflow: list[Any] = []
        self._capture: TurnTranscript | None = None
        self._captured_rows: dict[
            _Text | ThinkingRow | ActivityGroup, tuple[TurnTranscript, int]
        ] = {}
        self.display = False

    def attach(self, writer: Any) -> None:
        self._writer = writer

    @property
    def history_blocks(self) -> tuple[Any, ...]:
        """All structured conversation blocks of the current session, in order."""
        return tuple(self._history)

    @contextmanager
    def pause_history_recording(self) -> Iterator[None]:
        """Temporarily suppress raw chunk recording while structured blocks are appended."""
        prev = self._recording_history
        self._recording_history = False
        try:
            yield
        finally:
            self._recording_history = prev

    def clear_history(self) -> None:
        """Drop recorded session blocks when starting or switching sessions."""
        self._history.clear()
        self._banner = None
        self._fixed_prefix = 0

    def append_history(self, blocks: Iterable[Any]) -> None:
        """Append reconstructed structured blocks (e.g. from a resumed session)."""
        self._history.extend(blocks)

    def has_expandable_history(self) -> bool:
        """Whether the session shows any thinking or tool block that can be expanded."""
        return any(
            getattr(block, "expandable", False) and not getattr(block, "concealed", False)
            for block in self._history
        )

    def redraw_for_detail(self) -> str:
        """Re-render the full session history in the active detail mode.

        The activity final-only hid joins the redraw once final-only is off;
        while it stays on, a concealed group prints nothing here either.
        Updates ``self._blocks`` to hold the newest tail blocks that fit within
        the viewport budget and returns the committed scrollback text for every
        earlier block.
        """
        detail = self._detail()
        hiding = self._concealed()
        width = self._width()
        self.restore_overflow()

        changed_captures: set[TurnTranscript] = set()
        for block in self._history:
            revealed = not hiding and getattr(block, "concealed", False)
            if revealed:
                block.concealed = False
            if block in self._captured_rows and (
                revealed or getattr(block, "expanded", False) != detail
            ):
                changed_captures.add(self._captured_rows[block][0])
            restore = getattr(block, "restore_full", None)
            if callable(restore):
                restore()
            block.set_expanded(detail, width)

        try:
            budget = int(self._budget())
        except Exception:  # noqa: BLE001 - before the first layout pass
            budget = 0

        split = len(self._history)
        active_prefix = ""
        if self._holding():
            for index in range(split - 1, self._fixed_prefix - 1, -1):
                block = self._history[index]
                height = len(block.lines(width))
                if height > budget:
                    if block is self._active_group:
                        active_prefix = block.release_prefix(height - budget, width)
                        split = index
                    break
                budget -= height
                split = index

        self._blocks = [
            block for block in self._history[split:] if not getattr(block, "concealed", False)
        ]
        self._rebuild(width=width)
        self._relayout()
        self._sync_timer()
        self._notify_change()

        for capture in changed_captures:
            if capture.save is not None:
                capture.save(capture.render())

        return "".join(block.commit(width) for block in self._history[:split]) + active_prefix

    @property
    def active_capture(self) -> TurnTranscript | None:
        return self._capture

    def begin_capture(self, *, new_worker: bool = False) -> None:
        if new_worker and self._capture is not None and self._capture.save is not None:
            self.end_capture(sync=True)
        if self._capture is None:
            self._capture = TurnTranscript(self._width)

    def end_capture(self, *, sync: bool = False) -> TurnTranscript | None:
        capture, self._capture = self._capture, None
        if sync and capture is not None and capture.save is not None:
            capture.save(capture.render())
        return capture

    def _record(self, chunk: str | _Text | ThinkingRow | ActivityGroup) -> None:
        capture = self._capture
        if capture is None:
            return
        if not isinstance(chunk, str):
            self._captured_rows[chunk] = (capture, len(capture.chunks))
        capture.chunks.append(chunk)

    def _settle(self, block: _Text | ThinkingRow | ActivityGroup, text: str) -> None:
        captured = self._captured_rows.pop(block, None)
        if captured is not None:
            capture, index = captured
            capture.chunks[index] = text

    def _settle_activity(self, *, redraw: bool = False) -> None:
        group, self._active_group = self._active_group, None
        self._open = None
        if group is None:
            return
        was_settled = group.settled
        group.settle()
        if group.concealed:
            return  # nothing of it is on the page or in the scrollback
        if not group.expanded:
            group.page_start = 0
        if group.page_start and group.expanded and self._redraw_session is not None:
            # Replace the running header and any provisional rows already scrolled off.
            self._redraw_session()
        elif redraw and not was_settled and self._holding():
            self._changed()

    def settle_activity(self) -> None:
        """Close the active thinking/tool group at a turn boundary."""
        self._settle_activity(redraw=True)

    def show_banner(self, chunk: str) -> None:
        """Keep the banner on the same page as the conversation until it scrolls off."""
        self._banner = _Text(chunk)
        if self._holding():
            self._keep(self._banner)
        else:
            self._history.append(self._banner)
            self._fixed_prefix = len(self._history)
            self._printer(chunk)

    def update_banner(self, chunk: str) -> str | None:
        """Replace the current banner in history and repaint only if it is still live."""
        banner = self._banner
        if banner is None:
            return None
        if banner._omitted:
            banner.update_full(chunk)
            return None
        previous = banner.commit(self._width())
        banner.update(chunk)
        if banner in self._blocks:
            self._changed()
        return previous

    def emit(self, chunk: str) -> None:
        """Transcript sink: hold the chunk on the page, or pass it through."""
        if not self._holding():
            self._settle_activity(redraw=False)
            self._record(chunk)
            if self._recording_history and chunk.strip():
                self._history.append(_Text(chunk if chunk.endswith("\n") else chunk + "\n"))
                self._fixed_prefix = len(self._history)
            self._printer(chunk)
            return
        if chunk.strip():
            self._settle_activity(redraw=False)
            self._record(chunk)
            self._keep(_Text(chunk if chunk.endswith("\n") else chunk + "\n"))
        else:
            self._record(chunk)

    def show_independent(self, block: Any) -> None:
        """Keep one completed side exchange out of the main turn's saved transcript."""
        if not self._holding():
            self._history.append(block)
            self._fixed_prefix = len(self._history)
            self._printer(block.commit(self._width()))
            return
        # An open activity can grow beyond the viewport. Leave it at the
        # trailing edge so overflow can still release its prefix in order.
        for blocks in (self._history, self._blocks):
            if self._active_group is not None and blocks and blocks[-1] is self._active_group:
                blocks.insert(-1, block)
            else:
                blocks.append(block)
        self._changed()

    def show_steer(self, message: str, waiting: str) -> None:
        if not self._holding():
            self.emit(message)
            return
        self._settle_activity(redraw=False)
        row = _Text(message, waiting=waiting)
        self._record(row)
        self._keep(row)

    def settle_steers(self) -> None:
        changed = False
        for block in self._blocks:
            if isinstance(block, _Text) and block.waiting is not None:
                block.waiting = None
                changed = True
        for block in self._history:
            if isinstance(block, _Text) and block.waiting is not None:
                block.waiting = None
        if changed:
            self._changed()

    def handle_thinking(self, kind: str, text: str) -> bool:
        """Route one thinking notice to the segment it belongs to."""
        if kind == "drop":
            self._discard_open()
            return False
        if kind == "close":
            row, self._open = self._open, None
            if self._active_group is not None:
                opened_body = self._active_group.close_thinking()
                if self._holding() and not self._active_group.concealed:
                    self._changed()
                return opened_body
            if row is None:
                return False
            row.reel.settle()
            if self._holding():
                self._changed()
            return row.expanded and bool(row.text.strip())
        if kind != "delta":
            return False
        row = self._ensure_open()
        row.reel.push(text)
        if self._holding() and not self._active_group.concealed:
            self._changed()
        return False

    def handle_tool(self, closed: str, opened: str) -> None:
        """One tool row in both shapes: print the one the switch asks for, or keep it."""
        self.handle_tool_event("finish", "", closed, opened)

    def handle_tool_activity(
        self, phase: str, call_id: str, closed: str, opened: str, meta: dict[str, Any]
    ) -> None:
        """Group model tool calls with adjacent thinking under one live header."""
        if not self._holding():
            if phase != "start":
                chunk = opened if self._detail() else closed
                self._record(chunk)
                self._printer(chunk)
            return
        if phase == "start":
            group = self._ensure_active_group(
                lead_blank=closed.startswith("\n"), concealed=self._concealed()
            )
            self._open = None
            group.start_tool(call_id, closed, opened, meta)
            self._activity_changed(group)
            return
        target: ActivityGroup | None = None
        if call_id:
            for block in reversed(self._blocks):
                if isinstance(block, ActivityGroup) and block.owns_call(call_id):
                    target = block
                    break
            if target is None:
                for block in reversed(self._history):
                    if isinstance(block, ActivityGroup) and block.owns_call(call_id):
                        target = block
                        break
        if target is None:
            target = self._ensure_active_group(
                lead_blank=closed.startswith("\n"), concealed=self._concealed()
            )
        self._open = None
        target.finish_tool(call_id, closed, opened, meta)
        self._activity_changed(target)

    def _activity_changed(self, group: ActivityGroup) -> None:
        """A new step or result may change the header or a previously printed row."""
        if group.concealed:
            return
        if not group.expanded:
            group.page_start = 0
        if (group.page_start or group not in self._blocks) and self._redraw_session is not None:
            self._redraw_session()
        else:
            self._changed()

    def handle_tool_event(
        self, phase: str, call_id: str, closed: str, opened: str
    ) -> None:
        """Start or settle a standalone tool / verification row in place on the live page."""
        if not self._holding():
            if phase != "start":
                chunk = opened if self._detail() else closed
                self._record(chunk)
                self._printer(chunk)
            return
        self._settle_activity(redraw=False)
        if phase == "start":
            row = _Text(closed, opened, call_id=call_id or None)
            row.expanded = self._detail()
            self._record(row)
            self._keep(row)
            return
        if call_id:
            for block in reversed(self._blocks):
                if getattr(block, "call_id", None) == call_id:
                    block.update(closed, opened)
                    block.expanded = self._detail()
                    block.call_id = None
                    self._changed()
                    return
            for block in reversed(self._history):
                if getattr(block, "call_id", None) == call_id:
                    block.update(closed, opened)
                    block.expanded = self._detail()
                    block.call_id = None
                    if self._detail() and self._redraw_session is not None:
                        self._redraw_session()
                    return
        row = _Text(closed, opened)
        row.expanded = self._detail()
        self._record(row)
        self._keep(row)

    def fit(self) -> None:
        """Lay the live rows out, then give the page the room they left."""
        self._relayout()
        self.trim()
        self._notify_change()

    def on_resize(self, event: Any) -> None:
        # A narrower terminal folds the lines held, and the count decides the trim.
        if event.size.width != self._width_used:
            self._changed()
        elif self._blocks:
            try:
                budget = int(self._budget())
            except Exception:  # noqa: BLE001 - before the first layout pass
                return
            if self._lines > budget:
                self.fit()

    def handle_terminal_resize(self, width: int) -> None:
        """Rewrap the live page, retaining overflow until the layout settles."""
        target = max(1, width)
        if not self._holding() or not self._blocks:
            self._width_used = target
            if self._holding():
                self._rebuild(width=target)
            return
        self._rebuild(width=target)
        self.trim(width=target)
        self._relayout()
        self._sync_timer()

    def begin_resize(self) -> None:
        self._defer_overflow = True

    def restore_overflow(self) -> None:
        """Reconcile against the same block order that was on the terminal."""
        if self._deferred_overflow:
            self._blocks[:0] = self._deferred_overflow
            self._deferred_overflow = []

    def discard_scrolled(self, whole_blocks: int, omit_lines: int) -> None:
        """Forget a prefix the terminal has already stored in its scrollback.

        Nothing is printed. ``whole_blocks`` blocks are removed. ``omit_lines``
        leading lines of the next block are removed and the block itself stays
        when any of it is still on screen.
        """
        for index, block in enumerate(self._blocks[:whole_blocks]):
            if block is self._active_group:
                block.page_start += len(block.lines(self._width_used))
                del self._blocks[:index]
                return
            self._settle(block, block.commit(self._width_used))
        del self._blocks[:whole_blocks]
        if omit_lines > 0 and self._blocks:
            block = self._blocks[0]
            if block is self._active_group:
                block.page_start += omit_lines
                return
            self._settle(block, block.commit(self._width_used))
            if block.omit_leading_lines(omit_lines):
                self._blocks.pop(0)

    def publish_deferred_overflow(self) -> None:
        """Queue the evicted blocks to lead the first repaint at the new size."""
        blocks = self._deferred_overflow
        self._deferred_overflow = []
        self._defer_overflow = False
        if not blocks or not self._holding():
            return
        self._print_committed(blocks, self._width())

    def trim(self, *, width: int | None = None) -> None:
        """Move the oldest blocks into the scrollback once the page is full."""
        target_width = self._width() if width is None else max(1, width)
        moved = self._take_overflow(target_width)
        if self._defer_overflow:
            self._deferred_overflow.extend(moved)
        elif moved:
            self._print(moved, target_width)

    def _take_overflow(self, width: int) -> list[Any]:
        """Pop the oldest blocks that no longer fit. Does not print them."""
        try:
            budget = int(self._budget())
        except Exception:  # noqa: BLE001 - before the first layout pass
            return []
        target_width = max(1, width)
        moved = []
        lines = self._lines
        while self._blocks and lines > budget:
            block = self._blocks[0]
            if block is self._active_group:
                # Keep the same group and open thinking segment across viewport
                # boundaries. Only its rendered prefix moves into scrollback.
                prefix = block.release_prefix(lines - budget, target_width)
                if prefix:
                    moved.append(_Text(prefix))
                elif not moved:
                    self._rebuild(width=target_width)
                    return []
                break
            moved.append(self._blocks.pop(0))
            lines -= len(block.lines(target_width))
        if moved:
            self._rebuild(width=target_width)
        else:
            self._lines = lines
        return moved

    def flush(self) -> None:
        """Print the page into the scrollback, unless the writer already printed it."""
        self._settle_activity(redraw=False)
        self.restore_overflow()
        blocks, self._blocks = self._blocks, []
        self._active_group = None
        self._open = None
        if self._holding():
            self._print(blocks, self._width())
        self._stop_timer()

    def on_unmount(self) -> None:
        self._stop_timer()

    def _keep(self, block: Any) -> None:
        self._blocks.append(block)
        if self._recording_history:
            self._history.append(block)
        self._changed()

    def _changed(self) -> None:
        """Show the blocks as they are now, then keep the page within its budget."""
        self._rebuild()
        self.trim()
        self._sync_timer()
        self._notify_change()

    def _notify_change(self) -> None:
        """One deferred host notification per shape change; none if unwanted."""
        if self._after_change is not None and self.is_mounted:
            self.call_after_refresh(self._after_change)

    def _print(self, blocks: list[Any], width: int) -> None:
        """Blocks leave the page and their text goes above it in one step."""
        if not blocks:
            return
        self._rebuild(width=width)
        self._relayout()
        self._print_committed(blocks, width)
        self._sync_timer()

    def _print_committed(self, blocks: list[Any], width: int) -> None:
        chunks = []
        for block in blocks:
            chunk = block.commit(width)
            self._settle(block, chunk)
            chunks.append(chunk)
        self._printer("".join(chunks))

    def _rebuild(self, *, width: int | None = None) -> None:
        """Rebuild the page from the blocks; Textual measures the content at once."""
        target_width = self._width() if width is None else max(1, width)
        self._width_used = target_width
        text = Text()
        lines = 0
        ends: list[int] = []
        for block in self._blocks:
            for line in block.rich_lines(target_width):
                if lines:
                    text.append("\n")
                text.append(line)
                lines += 1
            ends.append(lines)
        self._block_ends = tuple(ends)
        self._lines = lines
        self.display = lines > 0
        self.update(text)

    def _relayout(self) -> None:
        """Bring the layout up to date now; the batch keeps it from repainting.

        ``refresh()`` only flags a change: Textual drops the cached
        arrangements when the widget's own loop runs, which is after the pass
        that streams a reply. A relayout before that would answer with the
        page as it was.
        """
        if not self.is_mounted:
            return
        self._layout_updates += 1
        for ancestor in self.ancestors:
            if not isinstance(ancestor, Widget):
                break
            ancestor._clear_arrangement_cache()
            ancestor._layout_updates += 1
            if not ancestor.styles.auto_dimensions:
                break
        with self.app.batch_update():
            self.screen._refresh_layout()

    def _sync_timer(self) -> None:
        """Run the clock while the open group or a running row shows a spinner."""
        if self._needs_clock():
            if self._timer is None and self.is_mounted:
                self._timer = self.set_interval(_TICK_SECONDS, self._tick)
        else:
            self._stop_timer()

    def _spinning_rows(self) -> bool:
        """Whether a standalone running row on the page still turns its mark."""
        return any(isinstance(block, _Text) and block.spinning for block in self._blocks)

    def _tick(self) -> None:
        spinning = self._spinning_rows()
        group = self._active_group
        if group is not None:
            if group.tick() or spinning:
                self._rebuild()
            self._sync_timer()
            return
        if spinning:
            self._rebuild()
        elif self._open is not None and self._open.reel.tick():
            self._rebuild()
        self._sync_timer()

    def _stop_timer(self) -> None:
        if self._timer is not None:
            self._timer.stop()
            self._timer = None

    def _needs_clock(self) -> bool:
        """Whether the page needs the clock (a spinner or a line replace)."""
        if self._spinning_rows():
            return True
        group = self._active_group
        if group is not None and group.concealed:
            return False
        if group is not None and group.needs_clock():
            return True
        row = self._open
        return row is not None and row.reel.busy()

    def _ensure_active_group(
        self, *, lead_blank: bool, concealed: bool = False
    ) -> ActivityGroup:
        group = self._active_group
        if group is not None and group.concealed != concealed:
            # The view switch changed mid-run: the open group closes where it
            # is (its in-flight calls still settle in place) and the activity
            # goes on in a group of the other kind.
            group.settle()
            self._open = None
            self._active_group = None
            if group in self._blocks:
                self._changed()
            group = None
        if group is None:
            palette = getattr(self._writer, "_palette", None)
            group = ActivityGroup(self._detail(), palette=palette)
            group.lead = lead_blank
            group.concealed = concealed
            self._active_group = group
            if self._holding():
                self._record(group)
                # Final-only keeps the group off the page; history and the
                # saved turn still hold it for the next ctrl+o redraw.
                if not concealed:
                    self._blocks.append(group)
                if self._recording_history:
                    self._history.append(group)
        return self._active_group

    def _ensure_open(self) -> ThinkingRow:
        # Keep the same row across deltas. Without the page (headless runs)
        # the writer prints each segment itself, so the row only keeps the shape.
        # The group is asked every time: a view switch mid-segment moves the
        # new text to a group of its own and leaves the visible row as it is.
        writer = self._writer
        lead = bool(writer is not None and writer.thinking_lead_blank())
        group = self._ensure_active_group(lead_blank=lead, concealed=self._concealed())
        if self._open is None:
            self._open = group.ensure_open_thinking()
        return self._open

    def _discard_open(self) -> None:
        self._open = None
        group = self._active_group
        if group is None:
            return
        empty = group.drop_open_thinking()
        if empty:
            self._active_group = None
            if group in self._history:
                self._history.remove(group)
            if group in self._blocks:
                self._blocks.remove(group)
                self._settle(group, "")
        if group.concealed:
            return
        if self._holding():
            if group.page_start and group.expanded and self._redraw_session is not None:
                self._redraw_session()
            else:
                self._changed()

    def _holding(self) -> bool:
        writer = self._writer
        return writer is not None and bool(writer.visual_thinking)

    def _concealed(self) -> bool:
        """Whether final-only is hiding the activity recorded from now on."""
        writer = self._writer
        return writer is not None and bool(writer.final_only)

    def _detail(self) -> bool:
        writer = self._writer
        return writer is not None and bool(writer.tool_detail)

    def _width(self) -> int:
        width = self.size.width
        if width <= 0:
            try:
                width = int(self.app.size.width)
            except Exception:  # noqa: BLE001 - before the first layout pass
                width = 80
        return max(1, width)
