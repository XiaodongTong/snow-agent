"""Inline terminal resize coordination, reflow math and cursor sync."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from rich.cells import cell_len
from rich.console import Console
from textual._compositor import InlineUpdate
from textual._loop import loop_last
from textual.geometry import Offset, Size
from textual.strip import Strip

#: Timeout waiting for the terminal's DSR cursor-position reply on resize.
_CURSOR_QUERY_TIMEOUT = 0.08
#: Distinct DSR column so resize queries never collide with ScreenReset (col 1)
#: or Textual's InlineUpdate query (col 0).
_RESIZE_QUERY_COLUMN = 2

#: Synchronized output (DEC mode 2026). Between both markers a terminal
#: presents the bytes as one update and keeps showing the cursor it had at
#: the first one. A frame carries the cursor through the region's top-left,
#: and a terminal draws the IME composition at its cursor: presented in
#: pieces, the composition flickers up there while a turn runs.
_SYNC_BEGIN = "\x1b[?2026h"
_SYNC_END = "\x1b[?2026l"


@dataclass(frozen=True)
class FrameSnapshot:
    """Plain-text geometry of the most recent inline frame written to the tty."""

    lines: tuple[str, ...]
    width: int
    height: int
    cursor: Offset
    shows_turn_tail: bool = True


def _erased_region_frame(
    frame: FrameSnapshot | None, *, rows: int, width: int, height: int
) -> FrameSnapshot:
    """Blank rows standing in for a region that was cleared but not repainted.

    Empty lines stay one row tall when the terminal narrows, so the next erase
    does not re-wrap the old text and climb into the shell line above.
    """
    count = max(1, rows)
    shows_turn_tail = True if frame is None else frame.shows_turn_tail
    # The erase parked on the region's top row. The next erase must not climb
    # above that cursor: the old input-row offset would reach the shell line.
    return FrameSnapshot(
        lines=tuple("" for _ in range(count)),
        width=max(1, width),
        height=max(1, height),
        cursor=Offset(0, 0),
        shows_turn_tail=shows_turn_tail,
    )


def _is_trimmable_space_style(style: Any) -> bool:
    """Padding spaces, including a filled background. Cursor marks stay.

    Textual paints the inline theme's background as a concrete color, so a
    default-background check leaves every row padded to the terminal width.
    A later narrower window wraps that padding and scrolls the page into the
    scrollback; the repaint then draws it a second time. Reverse, underline
    and strike are the input cursor (or a real glyph) and are not padding.
    """
    if style is None:
        return True
    return not (
        style.reverse or style.underline or style.underline2 or style.strike or style.overline
    )


def trim_strip_trailing_spaces(strip: Strip) -> tuple[Strip, bool]:
    """Crop trailing padding spaces so a narrower terminal does not wrap them."""
    trailing = 0
    for segment in reversed(strip._segments):
        text = segment.text
        if not text:
            continue
        if not _is_trimmable_space_style(segment.style):
            break
        stripped = text.rstrip(" ")
        trailing += len(text) - len(stripped)
        if stripped:
            break
    if trailing <= 0:
        return strip, False
    target_cells = max(0, strip.cell_length - trailing)
    return strip.crop(0, target_cells), True


def render_inline_update(
    renderable: InlineUpdate, console: Console, *, width: int | None = None
) -> tuple[str, tuple[str, ...]]:
    """Render an ``InlineUpdate`` and return ``(sequence, plain lines)``.

    Trailing padding spaces are cropped, background fill included. Any row that would still
    occupy the terminal's last column is cropped to ``width - 1`` and finished
    with ``CSI K``. A cell in the last column marks the row as soft-wrapped;
    on a later resize the terminal joins that row with the next one, so the
    cursor is no longer the logical line the live region was counted in and
    the repaint leaves the previous prompt on screen.
    """
    columns = width if width is not None and width > 0 else int(console.width or 0)
    strips = renderable.strips
    sequences: list[str] = []
    plain_lines: list[str] = []
    append = sequences.append
    for last, strip in loop_last(strips):
        trimmed, was_trimmed = trim_strip_trailing_spaces(strip)
        if columns > 1 and trimmed.cell_length >= columns:
            trimmed = trimmed.crop(0, columns - 1)
            was_trimmed = True
        plain_lines.append(trimmed.text)
        rendered = trimmed.render(console)
        # Clear the row from column 0 before writing its new content: tmux keeps
        # a row's prior cellsize when EL runs past column 0, causing shorter
        # rewritten rows to wrap phantom blank lines on a later narrowing.
        if was_trimmed or trimmed.cell_length < columns:
            append(f"\x1b[0m\x1b[K{rendered}\x1b[0m" if rendered else "\x1b[0m\x1b[K")
        else:
            append(rendered)
        if not last:
            append("\n")
    if renderable.clear:
        if len(strips) > 1:
            append("\n")
        append("\x1b[J")
    if len(strips) > 1:
        back_lines = len(strips) if renderable.clear else len(strips) - 1
        append(f"\x1b[{back_lines}A\r")
    else:
        append("\r")
    append("\x1b[6n")
    return "".join(sequences), tuple(plain_lines)


def wrapped_row_count(line: str, width: int) -> int:
    """Physical terminal rows ``line`` occupies after wrapping at ``width`` cells."""
    if width <= 0 or not line:
        return 1
    rows = 1
    col = 0
    for ch in line:
        cw = cell_len(ch)
        if cw <= 0:
            continue
        if col + cw > width and col > 0:
            rows += 1
            col = cw
        else:
            col += cw
    return rows


def cursor_sub_row(line: str, cursor_x: int, width: int) -> int:
    """0-based wrapped sub-row within ``line`` holding cell column ``cursor_x``."""
    if width <= 0 or cursor_x <= 0:
        return 0
    sub_row = 0
    col = 0
    target = 0
    for ch in line:
        cw = cell_len(ch)
        if cw <= 0:
            continue
        if target >= cursor_x:
            break
        if col + cw > width and col > 0:
            sub_row += 1
            col = cw
        else:
            col += cw
        target += cw
    if target < cursor_x:
        extra = cursor_x - target
        if col + extra > width:
            sub_row += (col + extra - 1) // width
    return sub_row


def rows_above_cursor(frame: FrameSnapshot | None, width: int) -> int:
    """Physical rows between the old live region's top-left and the cursor after reflow."""
    if frame is None or not frame.lines:
        return 0
    py = max(0, min(frame.cursor.y, len(frame.lines) - 1))
    total = sum(wrapped_row_count(frame.lines[i], width) for i in range(py))
    return total + cursor_sub_row(frame.lines[py], frame.cursor.x, width)


def live_region_rows(frame: FrameSnapshot | None, width: int) -> int:
    """Physical rows the last live region occupies after wrapping at ``width``."""
    if frame is None or not frame.lines:
        return 1
    return max(1, sum(wrapped_row_count(line, width) for line in frame.lines))


def scrolled_block_prefix(
    blocks: list[tuple[str, ...]] | tuple[tuple[str, ...], ...],
    rows: int,
    width: int,
) -> tuple[int, int]:
    """How much of the page the terminal has already scrolled above the viewport.

    ``rows`` counts physical rows at ``width``. A block is released whole only
    when every line sits in that prefix; ``omit_lines`` is the leading lines of
    the next block that are above the viewport too. The rest of that block stays
    on screen and must not be dropped.
    """
    if rows <= 0:
        return (0, 0)
    consumed = 0
    whole = 0
    for lines in blocks:
        if consumed >= rows:
            break
        if not lines:
            whole += 1
            continue
        heights = [wrapped_row_count(line, width) for line in lines]
        if consumed + sum(heights) <= rows:
            consumed += sum(heights)
            whole += 1
            continue
        remain = rows - consumed
        omit = 0
        taken = 0
        for height in heights:
            if taken + height <= remain:
                taken += height
                omit += 1
            else:
                break
        return (whole, omit)
    return (whole, 0)


#: Narrowing reflows width-1 rules (composer borders, the context row). tmux
#: then reports the cursor up to two rows above the reflowed frame, so an
#: erase that trusts the report alone leaves the old top row on screen and the
#: repaint copies it. Two rows covers that error. More than that, or clearing
#: from row 0 whenever the estimate is merely near the top, deletes lines that
#: have already left the page and will not be drawn again.
_REFLOW_SLOP = 2


def erase_live_region_sequence(
    *,
    cur_y: int | None,
    rows_above: int,
    region_rows: int,
    viewport_rows: int,
    slop: int = 0,
) -> str:
    """Erase only the live region with ``CSI 2K`` and park at its top-left.

    Never emits ``CSI 2J`` (which pushes the live region into tmux scrollback),
    ``CSI H``, or ``\\n`` (a line feed on the last row scrolls the banner into
    scrollback). The clear spans the reflowed live region, plus at most
    ``slop`` rows when the cursor report sits below that region. It does not
    span the terminal height. Clearing down to the bottom of the viewport, or
    climbing to row 0 just because the estimate is near the top, erases lines
    that have left the page and repaints the prompt at the top of the screen.
    When ``cur_y`` is unknown, move up by ``rows_above`` from the cursor,
    which is still on the input row.
    """
    rows = max(1, region_rows)
    viewport_rows = max(1, viewport_rows)
    rows_above = max(0, rows_above)
    if cur_y is not None:
        cur_y = min(max(0, cur_y), viewport_rows - 1)
        # Rows of the region already above the viewport are not cleared here;
        # they are out of the screen. Climb only to row 0.
        move_up = min(cur_y, rows_above)
        frame_top = cur_y - move_up
        extra = min(max(0, slop), frame_top) if rows_above <= cur_y else 0
        move_up += extra
        # Cursor-down stops at the bottom row. Move back up only as many rows
        # as we can actually clear, or the repaint will overwrite past output.
        rows = min(rows + extra, viewport_rows - (frame_top - extra))
    else:
        move_up = rows_above
        rows = min(rows, viewport_rows)
    prefix = "\r" + (f"\x1b[{move_up}A" if move_up > 0 else "")
    body = "\x1b[2K" + ("\x1b[B\x1b[2K" * (rows - 1) if rows > 1 else "")
    back = f"\x1b[{rows - 1}A\r" if rows > 1 else "\r"
    return prefix + body + back


def _refresh_modal_widgets(screen: Any) -> None:
    """Re-render modal lists, previews and headers immediately after a layout resize."""
    for picker in screen.query("PickerList"):
        updater = getattr(picker, "_update_rows", None)
        if callable(updater):
            updater()
    updater = getattr(screen, "_update_preview", None)
    if callable(updater):
        updater()
    updater = getattr(screen, "_update_position", None)
    if callable(updater):
        updater()
    for flow in screen.query("ProviderSetupFlow"):
        refresher = getattr(flow, "_refresh_setup_header", None)
        if callable(refresher):
            refresher()


def sync_app_cursor(app: Any) -> None:
    """Keep ``app.cursor_position`` on the active input row (or active modal control)."""
    try:
        if len(app.screen_stack) > 1:
            focused = app.screen.focused
            if focused is not None and hasattr(focused, "cursor_screen_offset"):
                target = focused.cursor_screen_offset
            elif focused is not None:
                target = focused.region.offset
            else:
                target = Offset(0, 0)
        else:
            target = app._input.cursor_screen_offset
        width = max(1, int(app.size.width))
        height = max(1, int(app.size.height))
        try:
            inline_h = max(1, int(app._get_inline_height()))
        except Exception:  # noqa: BLE001 - before the first layout pass
            inline_h = height
        max_y = max(0, min(height, inline_h) - 1)
        app.cursor_position = Offset(
            max(0, min(target.x, width - 1)),
            max(0, min(target.y, max_y)),
        )
    except Exception:  # noqa: BLE001 - teardown or unmounted widgets
        pass


class InlineResizeCoordinator:
    """Coalesces terminal resizes, clears stale live rows and keeps cursor in sync."""

    def __init__(self, app: Any) -> None:
        self._app = app
        self.pending = False
        self._generation = 0
        self._last_frame: FrameSnapshot | None = None
        self._last_rendered: tuple[str, Offset] | None = None
        self._last_height = 0
        self._pending_transcript: list[str] = []
        # Lines that just left the page. They lead the next repaint in one
        # write, so the cursor never rests on the region's top-left in between.
        self._leading_lines = ""
        self._task: asyncio.Task[None] | None = None
        # Overflow printed above the region on the last resize still sits on
        # screen. A later narrowing must not climb into those rows: they have
        # left the page and will not be drawn again.
        self._keep_above = False

    def begin_pending(self) -> int:
        """Freeze intermediate inline repaints until the settled resize renders."""
        self._generation += 1
        self.pending = True
        if self._task is not None and not self._task.done():
            self._task.cancel()
            self._task = None
        return self._generation

    def enqueue_transcript(self, chunk: str) -> None:
        self._pending_transcript.append(chunk)

    def settled_generation(self) -> int | None:
        """Identify the current layout, including size changes before SIGWINCH is handled."""
        if self.pending:
            return None
        app = self._app
        driver = app._driver
        if driver.is_inline and driver._get_terminal_size() != tuple(app.size):
            driver._schedule_resize()
            return None
        return self._generation

    def schedule_commit(self, driver: Any) -> None:
        app = self._app
        if app._closed or not app._running or app.is_headless:
            self.pending = False
            return
        if self._task is not None and not self._task.done():
            self._task.cancel()
        gen = self._generation
        self._task = asyncio.create_task(self.commit_resize(driver, gen))

    async def commit_resize(self, driver: Any, gen: int) -> None:
        """Query the post-reflow cursor row, clear the old live region, relayout and paint."""
        app = self._app
        try:
            while True:
                if gen != self._generation or app._closed or not app._running or app.is_headless:
                    return
                width, height = driver._get_terminal_size()
                width = max(1, width)
                height = max(1, height)
                cur_y: int | None = None
                if hasattr(driver, "query_cursor_row"):
                    query_col = min(_RESIZE_QUERY_COLUMN, max(0, width - 1))
                    cur_y = await driver.query_cursor_row(
                        query_col, timeout=_CURSOR_QUERY_TIMEOUT
                    )
                    if gen != self._generation or app._closed or not app._running:
                        return
                new_w, new_h = driver._get_terminal_size()
                if (max(1, new_w), max(1, new_h)) != (width, height):
                    continue
                break

            rows_above = rows_above_cursor(self._last_frame, width)
            region_rows = live_region_rows(self._last_frame, width)
            self._release_scrolled_page(cur_y=cur_y, rows_above=rows_above, width=width)
            frame = self._last_frame
            narrowing = frame is not None and width < frame.width
            slop = 0 if self._keep_above or not narrowing else _REFLOW_SLOP
            erase_seq = erase_live_region_sequence(
                cur_y=cur_y,
                rows_above=rows_above,
                region_rows=region_rows,
                viewport_rows=height,
                slop=slop,
            )
            driver.write(erase_seq)
            driver.flush()
            app._previous_cursor_position = Offset(0, 0)
            app._previous_inline_height = None
            # The region is blank now. A drag often supersedes this commit
            # before the repaint. Forgetting the frame made the next erase a
            # single row, and the repaint then scrolled the page into the
            # scrollback. Keeping the old text is worse on a narrow follow-up:
            # those lines wrap taller and the erase climbs into the shell
            # prompt. Remember the blank rows that were just cleared.
            erased = _erased_region_frame(
                frame, rows=region_rows, width=width, height=height
            )
            self._last_rendered = None
            self._last_height = height
            self.pending = False

            if self._pending_transcript:
                queued = self._pending_transcript[:]
                self._pending_transcript.clear()
                for chunk in queued:
                    app.write_transcript(chunk, refresh=False)

            tail = app._turn_tail
            tail._defer_overflow = True
            try:
                self.apply_layout(Size(width, height), driver=driver)
            finally:
                if tail._defer_overflow:
                    tail._defer_overflow = False
                    tail.publish_deferred_overflow()
            # A paint replaces the frame with the new text. A skipped repaint
            # leaves the blank rows, so the next erase stays the same height.
            if self._last_frame is None or self._last_frame is frame:
                self._last_frame = erased
        except asyncio.CancelledError:
            return
        finally:
            if self._task is asyncio.current_task():
                self._task = None

    def _release_scrolled_page(self, *, cur_y: int | None, rows_above: int, width: int) -> None:
        """Drop page rows the terminal already pushed into scrollback.

        Redrawing them would copy the conversation. Printing them would copy
        them again. A block that still has a line on screen stays; only its
        already-scrolled leading lines are removed.
        """
        if cur_y is None:
            return
        above = max(0, rows_above - max(0, cur_y))
        frame = self._last_frame
        tail = getattr(self._app, "_turn_tail", None)
        blocks = getattr(tail, "_blocks", None)
        if above <= 0 or frame is None or not frame.shows_turn_tail or not blocks:
            return
        old_width = max(1, frame.width)
        lines = [tuple(block.lines(old_width)) for block in blocks]
        whole, omit = scrolled_block_prefix(lines, above, max(1, width))
        if whole or omit:
            tail.discard_scrolled(whole, omit)

    def apply_layout(self, size: Size, *, driver: Any = None) -> None:
        """Apply ``size`` across widgets, modals and TurnTail, then paint once."""
        app = self._app
        if app._closed or not app._running:
            return
        width = max(1, size.width)
        height = max(1, size.height)
        target_size = Size(width, height)
        if driver is not None:
            driver._size = (width, height)
        app._size = target_size
        app._resize_event = None
        if getattr(app, "_resize_timer", None) is not None:
            app._resize_timer.stop()
            app._resize_timer = None

        with app.batch_update():
            app._writer.width = width
            app._update_status(width=width)
            app._update_status_model(width=width)
            app._refresh_bg_view(width=width)
            app._turn_tail.handle_terminal_resize(width)
            for screen in app._screen_stack:
                if screen.is_attached:
                    screen._refresh_layout(target_size)
                    _refresh_modal_widgets(screen)
            box = app._input
            if box.is_mounted:
                box._rewrap_and_refresh_virtual_size()
                box._refresh_height()
            app._turn_tail.handle_terminal_resize(width)
            if app.screen.is_attached:
                app.screen._refresh_layout(target_size)
            sync_app_cursor(app)

        if app.screen.is_current and not app._batch_count:
            tail = app._turn_tail
            # Rows that no longer fit are written before the repaint. The
            # repaint then starts below them; on a full screen that scrolls
            # the rows into scrollback, where a later erase cannot delete them.
            if tail._defer_overflow and tail._deferred_overflow and tail._holding():
                blocks = tail._deferred_overflow
                tail._deferred_overflow = []
                self._keep_above = True
                tail._printer("".join(block.commit(tail._width()) for block in blocks))
            else:
                app.screen._compositor_refresh()

    def on_app_resize(self, event: Any) -> None:
        """Handle headless / non-driver resize events."""
        app = self._app
        width = max(1, event.size.width)
        app._writer.width = width
        app._update_status(width=width)
        app._update_status_model(width=width)
        app._refresh_bg_view(width=width)
        app.call_after_refresh(app.fit_page)

    def display(
        self,
        screen: Any,
        renderable: Any,
        fallback: Callable[[Any, Any], None],
    ) -> None:
        """Display an inline update with trailing-space stripping and resize guard."""
        app = self._app
        if renderable is None or app._batch_count:
            return
        driver = app._driver
        if (
            not app._running
            or app._closed
            or app.is_headless
            or driver is None
            or not driver.is_inline
            or not isinstance(renderable, InlineUpdate)
        ):
            fallback(screen, renderable)
            return

        if self.pending:
            return
        get_size = getattr(driver, "_get_terminal_size", None)
        if callable(get_size):
            live_w, live_h = get_size()
            if (max(1, live_w), max(1, live_h)) != (app.size.width, app.size.height):
                scheduler = getattr(driver, "_schedule_resize", None)
                if callable(scheduler):
                    scheduler()
                    return

        console = app.console
        sync_app_cursor(app)
        cursor_position = app.screen.outer_size.clamp_offset(app.cursor_position)
        rendered_body, plain_lines = render_inline_update(
            renderable, console, width=app.size.width
        )
        lines, self._leading_lines = self._leading_lines, ""
        if not lines and (
            self._last_rendered is not None
            and self._last_rendered == (rendered_body, cursor_position)
            and app._previous_cursor_position == cursor_position
        ):
            app.post_display_hook()
            return
        try:
            terminal_sequence = (
                lines
                + Control_move(-app._previous_cursor_position)
                + rendered_body
                + Control_move(cursor_position)
            )
            if app._sync_available:
                # Both markers in the same write: the terminal never
                # presents this update with its cursor part-way through.
                terminal_sequence = _SYNC_BEGIN + terminal_sequence + _SYNC_END
            app._previous_cursor_position = cursor_position
            self._last_frame = FrameSnapshot(
                lines=plain_lines,
                width=app.size.width,
                height=app.size.height,
                cursor=cursor_position,
                shows_turn_tail=screen is app.screen_stack[0],
            )
            self._last_rendered = (rendered_body, cursor_position)
            self._last_height = app.size.height
        except Exception as error:  # noqa: BLE001 - delegate to Textual handler
            app._handle_exception(error)
        else:
            driver.write(terminal_sequence)
        driver.flush()
        app.post_display_hook()

    def write_transcript(self, chunk: str, *, refresh: bool = True) -> None:
        """Write a newline-terminated chunk above the live region (UI thread)."""
        app = self._app
        driver = app._driver
        if driver is None or app.is_headless or app._closed or not app._running:
            return
        if not chunk.endswith("\n"):
            chunk += "\n"
        if self.pending:
            self.enqueue_transcript(chunk)
            return
        get_size = getattr(driver, "_get_terminal_size", None)
        if callable(get_size) and driver.is_inline:
            live_w, live_h = get_size()
            if (max(1, live_w), max(1, live_h)) != (app.size.width, app.size.height):
                scheduler = getattr(driver, "_schedule_resize", None)
                if callable(scheduler):
                    scheduler()
                    self.enqueue_transcript(chunk)
                    return
        lines = (
            Control_move(-app._previous_cursor_position)
            + "\x1b[0m\r"
            + chunk.replace("\n", "\x1b[K\n")
        )
        app._previous_cursor_position = Offset(0, 0)
        self._last_rendered = None
        if refresh and driver.is_inline and not app._batch_count:
            # The lines and the repaint that follows leave as one write, from
            # the parked cursor and back to it. A terminal draws the IME
            # composition at its cursor, which must not rest on the region's
            # top-left between two writes.
            self._leading_lines = lines
            try:
                app.screen._compositor_refresh()
            finally:
                # No repaint took them: they still reach the terminal.
                if self._leading_lines:
                    self._leading_lines = ""
                    driver.write(lines)
                    driver.flush()
            return
        driver.write(lines)
        driver.flush()
        if refresh:
            app.screen._compositor_refresh()

    def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
        self._task = None


def Control_move(offset: Offset) -> str:
    """Return the ANSI cursor movement sequence for ``offset``."""
    from rich.control import Control

    if offset.x == 0 and offset.y == 0:
        return ""
    return Control.move(offset.x, offset.y).segment.text
