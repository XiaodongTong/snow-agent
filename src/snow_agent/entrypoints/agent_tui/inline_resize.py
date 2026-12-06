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


@dataclass(frozen=True)
class FrameSnapshot:
    """Plain-text geometry of the most recent inline frame written to the tty."""

    lines: tuple[str, ...]
    width: int
    height: int
    cursor: Offset


def _is_trimmable_space_style(style: Any) -> bool:
    if style is None:
        return True
    if style.reverse or style.underline or style.underline2 or style.strike or style.overline:
        return False
    bgcolor = style.bgcolor
    return bgcolor is None or bool(bgcolor.is_default)


def trim_strip_trailing_spaces(strip: Strip) -> tuple[Strip, bool]:
    """Crop trailing default-background spaces so narrow terminals do not wrap padding."""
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

    Trailing default-background spaces are cropped. Any row that would still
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
        # Always erase the remainder of the row. A full-width rule otherwise
        # sits in the last column and the next resize reflows it into the prompt.
        if was_trimmed or trimmed.cell_length < columns:
            append(f"{rendered}\x1b[0m\x1b[K" if rendered else "\x1b[0m\x1b[K")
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


def erase_live_region_sequence(
    *, cur_y: int | None, rows_above: int, region_rows: int
) -> str:
    """Erase only the live region with ``CSI 2K`` and park at its top-left.

    Never emits ``CSI 2J`` (which pushes the live region into tmux scrollback),
    ``CSI H``, or ``\\n`` (a line feed on the last row scrolls the banner into
    scrollback). The clear spans the reflowed live region only — not the
    terminal height. Clearing down to the bottom of the viewport, or climbing
    to row 0 when the cursor report is missing, erases the banner that sits
    above the region and repaints the prompt at the top of the screen.
    When ``cur_y`` is unknown, move up by ``rows_above`` from the cursor,
    which is still on the input row.
    """
    rows = max(1, region_rows)
    if cur_y is not None:
        move_up = min(max(0, cur_y), max(0, rows_above))
    else:
        move_up = max(0, rows_above)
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
        self._task: asyncio.Task[None] | None = None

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
            erase_seq = erase_live_region_sequence(
                cur_y=cur_y,
                rows_above=rows_above,
                region_rows=region_rows,
            )
            driver.write(erase_seq)
            driver.flush()
            app._previous_cursor_position = Offset(0, 0)
            app._previous_inline_height = None
            self._last_frame = None
            self._last_rendered = None
            self._last_height = height
            self.pending = False

            if self._pending_transcript:
                queued = self._pending_transcript[:]
                self._pending_transcript.clear()
                for chunk in queued:
                    app.write_transcript(chunk, refresh=False)

            self.apply_layout(Size(width, height), driver=driver)
        except asyncio.CancelledError:
            return
        finally:
            if self._task is asyncio.current_task():
                self._task = None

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
        if (
            self._last_rendered is not None
            and self._last_rendered == (rendered_body, cursor_position)
            and app._previous_cursor_position == cursor_position
        ):
            app.post_display_hook()
            return
        app._begin_update()
        try:
            try:
                terminal_sequence = (
                    Control_move(-app._previous_cursor_position)
                    + rendered_body
                    + Control_move(cursor_position)
                )
                app._previous_cursor_position = cursor_position
                self._last_frame = FrameSnapshot(
                    lines=plain_lines,
                    width=app.size.width,
                    height=app.size.height,
                    cursor=cursor_position,
                )
                self._last_rendered = (rendered_body, cursor_position)
                self._last_height = app.size.height
            except Exception as error:  # noqa: BLE001 - delegate to Textual handler
                app._handle_exception(error)
            else:
                driver.write(terminal_sequence)
        finally:
            app._end_update()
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
        app._driver.write(Control_move(-app._previous_cursor_position))
        app._driver.write("\x1b[0m\r")
        app._driver.write(chunk.replace("\n", "\x1b[K\n"))
        app._previous_cursor_position = Offset(0, 0)
        self._last_rendered = None
        app._driver.flush()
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
