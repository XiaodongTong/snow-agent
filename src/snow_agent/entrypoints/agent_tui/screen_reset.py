"""Move the visible conversation into the terminal scrollback before new output.

The screen is never erased. An erase loses the lines on terminals that do
not keep them, and tmux stores an erased screen together with the live
region, which is then painted a second time. Instead the live region is
blanked where it stands and the rows above it are scrolled into the
scrollback, one line feed each, so every transcript row lands there once
and no live row does.

The count of those rows comes from a cursor position report: a repaint
queries column 0, so the reset asks from another column and takes the
answer on that column, which only its own query can produce. A terminal
that never answers gets the whole screen scrolled, blank rows included,
and is not asked again.
"""

from __future__ import annotations

from collections.abc import Callable
from time import monotonic
from typing import Any

from rich.control import Control
from textual.geometry import Offset

_QUERY_COLUMN = 1
_POLL_SECONDS = 0.01
_REPORT_TIMEOUT_SECONDS = 0.25


class ScreenReset:
    """Scrolls the visible conversation away and restarts the chat at the top row."""

    def __init__(self, app: Any) -> None:
        self._app = app
        self._poll: Any = None
        self._after: Callable[[], None] | None = None
        self._query_generation: int | None = None
        self._deadline = 0.0
        self._flushed = False
        self._deaf = False

    @property
    def pending(self) -> bool:
        return self._after is not None

    def start(
        self, note: str | None = None, *, after: Callable[[], None] | None = None
    ) -> None:
        """Commit and scroll the page, then run ``after`` or redraw the banner."""
        self.stop()
        app = self._app
        if app._closed or not app._running:
            return
        self._after = after or (lambda: app._print_banner((note,) if note else ()))
        self._flushed = False
        if app._driver is None or app.is_headless:
            app._turn_tail.flush()
            self._finish()
            return
        self._poll = app.set_interval(_POLL_SECONDS, self._advance)
        self._advance()

    def stop(self) -> None:
        """Forget a pending scroll; a reset in flight ends here."""
        if self._poll is not None:
            self._poll.stop()
        self._poll = self._after = self._query_generation = None

    def _advance(self) -> None:
        app = self._app
        if app._closed or not app._running:
            self.stop()
        if not self.pending:
            return

        resize = app._resize_coordinator
        generation = resize.settled_generation()
        if generation is None:
            return
        if not self._flushed:
            self._flushed = True
            app._turn_tail.flush()
            # The picker may have just closed with an empty page to flush.
            # Paint the chat at its actual height before measuring its top row.
            app.screen._refresh_layout(app.size)
            if resize.settled_generation() != generation:
                return
        if self._deaf:
            self._scroll(None)
            return
        if self._query_generation != generation:
            self._query_generation = generation
            self._ask()
            self._deadline = monotonic() + _REPORT_TIMEOUT_SECONDS
            return
        row = self._reported_row()
        if row is not None or monotonic() >= self._deadline:
            self._deaf = row is None
            self._scroll(row)

    def _ask(self) -> None:
        """Ask the terminal which row the live region starts on."""
        app = self._app
        column, row = app._previous_cursor_position
        # A repaint that follows sends its own query (column 0), whose answer
        # lands after ours: keep every report, not only the latest one.
        app._driver.cursor_reports.clear()
        app._driver.write(
            Control.move(-column, -row).segment.text
            + f"\x1b[{_QUERY_COLUMN}C\x1b[6n\r"
            + Control.move(column, row).segment.text
        )
        app._driver.flush()

    def _reported_row(self) -> int | None:
        """The row our query was answered with, or ``None`` until it arrives."""
        reports = self._app._driver.cursor_reports
        return next((row for column, row in reports if column == _QUERY_COLUMN), None)

    def _scroll(self, top_row: int | None) -> None:
        """Blank the live region, scroll ``top_row`` rows away, return to the top.

        ``None`` scrolls the whole screen.
        """
        app = self._app
        height = app.size.height
        rows = max(1, app._get_inline_height())
        column, line = app._previous_cursor_position
        scrolled = height if top_row is None else min(max(top_row, 0), height)
        app._driver.write(
            Control.move(-column, -line).segment.text
            + "\x1b[2K"
            + "\x1b[B\x1b[2K" * (rows - 1)
            + (f"\x1b[{rows - 1}A" if rows > 1 else "")
            # The last row takes one line feed per row above the region.
            + f"\r\x1b[{height - 1}B\r" + "\n" * scrolled
            + f"\x1b[{height - 1}A\r"
        )
        app._driver.flush()
        app._previous_cursor_position = Offset(0, 0)
        self._finish()

    def _finish(self) -> None:
        after = self._after
        self.stop()
        if after is not None:
            after()
