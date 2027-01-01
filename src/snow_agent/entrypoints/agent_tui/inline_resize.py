"""Inline terminal resize coordination, reflow math and cursor sync."""

from __future__ import annotations

import asyncio
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from rich.cells import cell_len
from rich.color import ColorType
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
    block_ends: tuple[int, ...] = ()
    #: Per-line indices of wide glyphs without a truecolor RGB background.
    #: Populated only on tmux 3.8, whose reflow counts those compact padding
    #: cells as an extra width-1 column.
    padded_wide: tuple[frozenset[int], ...] = ()


def _erased_region_frame(
    *, rows: int, width: int, height: int
) -> FrameSnapshot:
    """Blank rows standing in for a region that was cleared but not repainted.

    Empty lines stay one row tall when the terminal narrows, so the next erase
    does not re-wrap the old text and climb into the shell line above.
    """
    count = max(1, rows)
    # The erase parked on the region's top row. The next erase must not climb
    # above that cursor: the old input-row offset would reach the shell line.
    return FrameSnapshot(
        lines=tuple("" for _ in range(count)),
        width=max(1, width),
        height=max(1, height),
        cursor=Offset(0, 0),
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
    # A terminal may already be narrower than the PTY, even after our
    # final size check. Only explicit newlines may advance this frame.
    # Restore autowrap before the cursor query and any transcript output.
    sequences: list[str] = ["\x1b[?7l"]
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
    append("\x1b[?7h\x1b[6n")
    return "".join(sequences), tuple(plain_lines)


def _detect_tmux_padded_reflow() -> bool:
    """Detect tmux 3.8's compact wide-glyph padding-cell reflow bug."""
    tmux_env = os.environ.get("TMUX")
    if not tmux_env:
        return False
    socket = tmux_env.split(",", 1)[0]
    cmd = (
        ["tmux", "-S", socket, "display-message", "-p", "#{version}"]
        if socket
        else ["tmux", "-V"]
    )
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=0.2, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    if proc.returncode != 0:
        return False
    return proc.stdout.strip() in ("3.8", "tmux 3.8")


def _strip_padded_wide_indices(strip: Strip) -> frozenset[int]:
    """Indices of wide characters lacking a truecolor RGB background in ``strip``."""
    indices: list[int] = []
    idx = 0
    for segment in strip._segments:
        text = segment.text
        if not text or segment.control:
            continue
        style = segment.style
        bgcolor = style.bgcolor if style is not None else None
        compact = bgcolor is None or bgcolor.type != ColorType.TRUECOLOR
        for ch in text:
            if compact and cell_len(ch) == 2:
                indices.append(idx)
            idx += 1
    return frozenset(indices)


def wrapped_row_count(
    line: str, width: int, *, padded_wide: frozenset[int] | None = None
) -> int:
    """Physical terminal rows ``line`` occupies after wrapping at ``width`` cells."""
    if width <= 0 or not line:
        return 1
    rows = 1
    col = 0
    pending_pad = False
    for idx, ch in enumerate(line):
        cw = cell_len(ch)
        if cw <= 0:
            continue
        if pending_pad:
            rows += 1
            col = 1
            pending_pad = False
        if col + cw > width and col > 0:
            rows += 1
            col = cw
        else:
            col += cw
        if padded_wide and cw == 2 and idx in padded_wide:
            if col >= width:
                pending_pad = True
            else:
                col += 1
    return rows


def cursor_sub_row(
    line: str, cursor_x: int, width: int, *, padded_wide: frozenset[int] | None = None
) -> int:
    """0-based wrapped sub-row within ``line`` holding cell column ``cursor_x``."""
    if width <= 0 or cursor_x <= 0:
        return 0
    sub_row = 0
    col = 0
    target = 0
    pending_pad = False
    for idx, ch in enumerate(line):
        cw = cell_len(ch)
        if cw <= 0:
            continue
        if pending_pad:
            sub_row += 1
            col = 1
            pending_pad = False
        if target >= cursor_x:
            break
        if col + cw > width and col > 0:
            sub_row += 1
            col = cw
        else:
            col += cw
        if padded_wide and cw == 2 and idx in padded_wide:
            if col >= width:
                pending_pad = True
            else:
                col += 1
        target += cw
    if target < cursor_x:
        if pending_pad:
            sub_row += 1
            col = 1
        extra = cursor_x - target
        if col + extra > width:
            sub_row += (col + extra - 1) // width
    return sub_row


def _line_padded(frame: FrameSnapshot, index: int) -> frozenset[int] | None:
    if not frame.padded_wide or index >= len(frame.padded_wide):
        return None
    return frame.padded_wide[index]


def rows_above_cursor(frame: FrameSnapshot | None, width: int) -> int:
    """Physical rows between the old live region's top-left and the cursor after reflow."""
    if frame is None or not frame.lines:
        return 0
    py = max(0, min(frame.cursor.y, len(frame.lines) - 1))
    total = sum(
        wrapped_row_count(frame.lines[i], width, padded_wide=_line_padded(frame, i))
        for i in range(py)
    )
    return total + cursor_sub_row(
        frame.lines[py], frame.cursor.x, width, padded_wide=_line_padded(frame, py)
    )


def live_region_rows(frame: FrameSnapshot | None, width: int) -> int:
    """Physical rows the last live region occupies after wrapping at ``width``."""
    if frame is None or not frame.lines:
        return 1
    return max(
        1,
        sum(
            wrapped_row_count(line, width, padded_wide=_line_padded(frame, i))
            for i, line in enumerate(frame.lines)
        ),
    )


def scrolled_block_prefix(
    blocks: list[tuple[str, ...]] | tuple[tuple[str, ...], ...],
    rows: int,
    width: int,
    *,
    padded_wide: (
        list[tuple[frozenset[int], ...]]
        | tuple[tuple[frozenset[int], ...], ...]
        | None
    ) = None,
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
    for block_idx, lines in enumerate(blocks):
        if consumed >= rows:
            break
        if not lines:
            whole += 1
            continue
        flags = padded_wide[block_idx] if padded_wide and block_idx < len(padded_wide) else ()
        heights = [
            wrapped_row_count(line, width, padded_wide=flags[i] if i < len(flags) else None)
            for i, line in enumerate(lines)
        ]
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


def erase_live_region_sequence(
    *,
    cur_y: int | None,
    rows_above: int,
    region_rows: int,
    viewport_rows: int,
) -> str:
    """Erase only the live region with ``CSI 2K`` and park at its top-left.

    Never emits ``CSI 2J`` (which pushes the live region into tmux scrollback),
    ``CSI H``, or ``\\n`` (a line feed on the last row scrolls the banner into
    scrollback). Never add speculative rows above
    the measured region: they belong to the transcript or the shell.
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
        # Cursor-down stops at the bottom row. Move back up only as many rows
        # as we can actually clear, or the repaint will overwrite past output.
        rows = min(rows, viewport_rows - frame_top)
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
        # tmux 3.8 can count a wide glyph's padding cell again when it
        # reflows an indexed background. Keep Textual's RGB backgrounds
        # on the wire so the last frame and tmux agree on scrolled rows.
        # tmux handles color conversion for the attached terminal.
        self._frame_console = app.console
        if os.environ.get("TMUX") and app.console.color_system in ("standard", "256"):
            self._frame_console = Console(color_system="truecolor", force_terminal=True)
        self._tmux_padded_reflow = _detect_tmux_padded_reflow()
        self.pending = False
        self._generation = 0
        self._last_frame: FrameSnapshot | None = None
        self._last_rendered: tuple[str, Offset] | None = None
        self._pending_transcript: list[str] = []
        self._pending_clear_screen = False
        self._task: asyncio.Task[None] | None = None

    @property
    def has_pending_redraw(self) -> bool:
        return self._pending_clear_screen

    def prepare_session_redraw(self, prefix: str) -> None:
        """Queue a full screen + scrollback clear and session rewrite for the next paint."""
        self._pending_clear_screen = True
        self._pending_transcript = [prefix] if prefix else []
        self._app._previous_cursor_position = Offset(0, 0)
        self._app._previous_inline_height = None
        self._last_frame = None
        self._last_rendered = None

    def begin_pending(self) -> int:
        """Freeze intermediate inline repaints until the settled resize renders."""
        self._generation += 1
        self.pending = True
        self._app._turn_tail.begin_resize()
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

            tail = app._turn_tail
            tail.restore_overflow()
            frame = self._last_frame
            rows_above = rows_above_cursor(frame, width)
            region_rows = live_region_rows(frame, width)
            retained = self._release_scrolled_page(
                cur_y=cur_y, rows_above=rows_above, width=width
            )
            # Leave the visible remainder of a block split by scrollback in
            # place. Climbing to row zero would cut it in two or copy its start.
            if retained and cur_y is not None:
                rows_above = max(0, cur_y - retained)
                region_rows = max(1, height - retained)
            erase_seq = erase_live_region_sequence(
                cur_y=cur_y,
                rows_above=rows_above,
                region_rows=region_rows,
                viewport_rows=height,
            )
            driver.write(erase_seq)
            driver.flush()
            app._previous_cursor_position = Offset(0, 0)
            app._previous_inline_height = None
            self._last_frame = _erased_region_frame(
                rows=region_rows, width=width, height=height
            )
            self._last_rendered = None

            # Keep the output gate closed through layout. Even a transcript
            # eviction must wait for the final size check in display().
            self.apply_layout(Size(width, height), driver=driver)
            if gen != self._generation or app._closed or not app._running:
                return
            tail.publish_deferred_overflow()
            self.pending = False
            if app.screen.is_current and not app._batch_count:
                app.screen._compositor_refresh()
        except asyncio.CancelledError:
            return
        finally:
            if self._task is asyncio.current_task():
                self._task = None

    def _release_scrolled_page(self, *, cur_y: int | None, rows_above: int, width: int) -> int:
        """Return visible rows to preserve below a boundary inside a block."""
        frame = self._last_frame
        if cur_y is None or frame is None or not frame.block_ends:
            return 0
        above = rows_above - max(0, cur_y)
        if above <= 0:
            return 0

        # Streaming can grow or evict blocks during a drag. Only the rows
        # actually written to the terminal can have entered scrollback.
        blocks = []
        padded_blocks = []
        start = 0
        for end in frame.block_ends:
            blocks.append(frame.lines[start:end])
            padded_blocks.append(frame.padded_wide[start:end] if frame.padded_wide else ())
            start = end
        padded_arg = padded_blocks if frame.padded_wide else None
        whole, omit = scrolled_block_prefix(blocks, above, width, padded_wide=padded_arg)
        retained = 0
        if whole < len(blocks):
            def block_height(block_idx: int) -> int:
                flags = padded_blocks[block_idx] if padded_arg else ()
                return sum(
                    wrapped_row_count(
                        line, width, padded_wide=flags[i] if i < len(flags) else None
                    )
                    for i, line in enumerate(blocks[block_idx])
                )

            before = sum(block_height(i) for i in range(whole))
            boundary = blocks[whole]
            # A leading separator can be dropped independently. Never use
            # a count of folded rows to slice source text or ANSI sequences.
            if above > before and not (omit == 1 and not boundary[0] and above == before + 1):
                retained = before + block_height(whole) - above
                whole += 1
                omit = 0
        self._app._turn_tail.discard_scrolled(whole, omit)
        return retained

    def apply_layout(self, size: Size, *, driver: Any = None) -> None:
        """Apply ``size`` across widgets, modals and TurnTail, without painting."""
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
            app._side.refresh()
            app._update_status(width=width)
            app._update_status_model(width=width)
            app._refresh_subagent_view(width=width)
            app._input.resize_menu()
            app._turn_tail.handle_terminal_resize(width)
            for screen in app._screen_stack:
                if screen.is_attached:
                    screen._refresh_layout(target_size)
                    _refresh_modal_widgets(screen)
            box = app._input
            if box.is_mounted:
                box._rewrap_and_refresh_virtual_size()
                box._refresh_height()
                # Reclaim space from conversation blocks that left the live
                # region during reflow, using the new composer dimensions.
                box.resize_menu()
            app._turn_tail.handle_terminal_resize(width)
            if app.screen.is_attached:
                app.screen._refresh_layout(target_size)
            sync_app_cursor(app)

    def on_app_resize(self, event: Any) -> None:
        """Handle headless / non-driver resize events."""
        app = self._app
        width = max(1, event.size.width)
        app._writer.width = width
        app._side.refresh()
        app._update_status(width=width)
        app._update_status_model(width=width)
        app._refresh_subagent_view(width=width)
        app.call_after_refresh(app._input.resize_menu)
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

        if self.settled_generation() is None:
            return

        sync_app_cursor(app)
        cursor_position = app.screen.outer_size.clamp_offset(app.cursor_position)
        rendered_body, plain_lines = render_inline_update(
            renderable, self._frame_console, width=app.size.width
        )
        if self.settled_generation() is None:
            return
        lines = "".join(self._pending_transcript)
        clear_screen = self._pending_clear_screen
        if not clear_screen and not lines and (
            self._last_rendered is not None
            and self._last_rendered == (rendered_body, cursor_position)
            and app._previous_cursor_position == cursor_position
        ):
            app.post_display_hook()
            return
        try:
            clear_prefix = "\x1b[2J\x1b[3J\x1b[H" if clear_screen else ""
            move_origin = "" if clear_screen else Control_move(-app._previous_cursor_position)
            terminal_sequence = (
                clear_prefix
                + move_origin
                + (_transcript_sequence(lines) if lines else "")
                + rendered_body
                + Control_move(cursor_position)
            )
            if app._sync_available:
                # Both markers in the same write: the terminal never
                # presents this update with its cursor part-way through.
                terminal_sequence = _SYNC_BEGIN + terminal_sequence + _SYNC_END
            app._previous_cursor_position = cursor_position
            padded_wide = (
                tuple(_strip_padded_wide_indices(strip) for strip in renderable.strips)
                if self._tmux_padded_reflow
                else ()
            )
            self._last_frame = FrameSnapshot(
                lines=plain_lines,
                width=app.size.width,
                height=app.size.height,
                cursor=cursor_position,
                block_ends=app._turn_tail._block_ends if screen is app.screen_stack[0] else (),
                padded_wide=padded_wide,
            )
            self._last_rendered = (rendered_body, cursor_position)
        except Exception as error:  # noqa: BLE001 - delegate to Textual handler
            app._handle_exception(error)
        else:
            driver.write(terminal_sequence)
            self._pending_transcript.clear()
            self._pending_clear_screen = False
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
        self.enqueue_transcript(chunk)
        if self.settled_generation() is None:
            return
        if refresh and driver.is_inline and not app._batch_count:
            app.screen._compositor_refresh()
            return
        driver.write(
            Control_move(-app._previous_cursor_position)
            + _transcript_sequence("".join(self._pending_transcript))
        )
        driver.flush()
        self._pending_transcript.clear()
        app._previous_cursor_position = Offset(0, 0)
        self._last_rendered = None
        if refresh:
            app.screen._compositor_refresh()

    def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
        self._task = None


def _transcript_sequence(chunk: str) -> str:
    return "\x1b[0m\r" + chunk.replace("\n", "\x1b[K\n")


def Control_move(offset: Offset) -> str:
    """Return the ANSI cursor movement sequence for ``offset``."""
    from rich.control import Control

    if offset.x == 0 and offset.y == 0:
        return ""
    return Control.move(offset.x, offset.y).segment.text
