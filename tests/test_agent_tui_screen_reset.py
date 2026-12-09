"""The /new and /clear screen reset: which bytes reach the terminal, and when.

The reset drives the live driver directly, so these tests stand in for the
terminal: a scripted driver records what is written to it and answers the
cursor position report like a terminal would, or stays silent.
"""

from __future__ import annotations

from collections import deque
from types import SimpleNamespace
from typing import Any

from textual.geometry import Offset, Size

from snow_agent.entrypoints.agent_tui.screen_reset import ScreenReset


class _Timer:
    def __init__(self) -> None:
        self.stopped = False

    def stop(self) -> None:
        self.stopped = True


class _Driver:
    """Writes are recorded; ``cursor_reports`` is what the "terminal" answered."""

    def __init__(self) -> None:
        self.written = ""
        self.flushes = 0
        self.cursor_reports: deque[tuple[int, int]] = deque(maxlen=8)

    def write(self, data: str) -> None:
        self.written += data

    def flush(self) -> None:
        self.flushes += 1


class _Tail:
    def __init__(self) -> None:
        self.flushed = 0

    def flush(self) -> None:
        self.flushed += 1


class _App:
    """The few attributes and hooks ``ScreenReset`` uses on the chat app."""

    def __init__(
        self, *, height: int = 24, rows: int = 3, cursor: tuple[int, int] = (2, 1)
    ) -> None:
        self._driver = _Driver()
        self._turn_tail = _Tail()
        self.is_headless = False
        self._closed = False
        self._running = True
        self._previous_cursor_position = Offset(*cursor)
        self._rows = rows
        self.size = Size(80, height)
        self.banners: list[tuple[str, ...]] = []
        self.scheduled: dict[str, Any] = {}
        self.generation: int | None = 0
        self._resize_coordinator = SimpleNamespace(settled_generation=lambda: self.generation)
        self.screen = SimpleNamespace(_refresh_layout=lambda _size: None)

    def _get_inline_height(self) -> int:
        return self._rows

    def _print_banner(self, notes: Any = ()) -> None:
        self.banners.append(tuple(notes))

    def set_interval(self, _seconds: float, callback: Any) -> _Timer:
        self.scheduled["poll"] = callback
        return _Timer()

def test_page_is_flushed_and_the_row_asked_before_anything_scrolls() -> None:
    app = _App()
    ScreenReset(app).start("previous session s1 kept on disk.")

    assert app._turn_tail.flushed == 1  # the held page is final before the screen moves
    # back to the region's top-left, one column aside, ask, then return to the cursor
    assert app._driver.written == "\x1b[2D\x1b[1A\x1b[1C\x1b[6n\r\x1b[2C\x1b[1B"
    assert app.banners == [] and "poll" in app.scheduled


def test_reported_top_row_scrolls_exactly_the_rows_above_the_region() -> None:
    app = _App(height=24, rows=3, cursor=(4, 2))
    reset = ScreenReset(app)
    reset.start()
    asked = len(app._driver.written)

    app._driver.cursor_reports.append((0, 7))  # a repaint's report: column 0, not ours
    app.scheduled["poll"]()
    assert len(app._driver.written) == asked  # still waiting

    # ours arrives between two repaint reports, which must not hide it
    app._driver.cursor_reports.extend([(1, 7), (0, 7)])
    app.scheduled["poll"]()
    assert app._driver.written[asked:] == (
        "\x1b[4D\x1b[2A"  # back to the region's top-left
        "\x1b[2K\x1b[B\x1b[2K\x1b[B\x1b[2K\x1b[2A\r"  # its three rows blanked in place
        "\x1b[23B\r" + "\n" * 7 + "\x1b[23A\r"  # seven rows scroll away; back to the top
    )
    assert app._previous_cursor_position == Offset(0, 0)
    assert app.banners == [()]  # the banner follows on the empty screen
    assert app._driver.flushes == 2


def test_a_silent_terminal_scrolls_the_whole_screen_and_is_not_asked_again() -> None:
    app = _App(height=24, rows=3)
    reset = ScreenReset(app)
    reset.start("note")
    app.scheduled["poll"]()  # nothing answers: no report ever lands
    assert app.banners == []

    reset._deadline = 0
    app.scheduled["poll"]()
    assert "\n" * 24 in app._driver.written  # every row, blank ones included
    assert app.banners == [("note",)]

    app._driver.written = ""
    reset.start()
    assert "\x1b[6n" not in app._driver.written  # asked once per terminal, no more
    assert "\n" * 24 in app._driver.written and app.banners[-1] == ()


def test_an_answer_that_raced_the_last_poll_still_scrolls_exactly() -> None:
    app = _App(height=24, rows=3)
    reset = ScreenReset(app)
    reset.start()

    app._driver.cursor_reports.append((1, 5))  # landed after the last poll ran
    reset._deadline = 0
    app.scheduled["poll"]()
    assert "\n" * 5 in app._driver.written and "\n" * 6 not in app._driver.written
    assert app._driver.cursor_reports and not reset._deaf


def test_headless_app_only_prints_the_banner() -> None:
    app = _App()
    app.is_headless = True
    ScreenReset(app).start("note")

    assert app._driver.written == "" and app.banners == [("note",)]


def test_a_reset_in_flight_ends_when_the_app_shuts_down() -> None:
    app = _App()
    reset = ScreenReset(app)
    output = []
    reset.start(after=lambda: output.append("replay"))
    app._closed = True  # the app exited while the report was still pending
    app.scheduled["poll"]()

    assert app._driver.written.endswith("\x1b[1B") and output == []
    assert not reset.pending


def test_reset_waits_for_resize_and_requeries_before_running_callback_once() -> None:
    app = _App()
    reset = ScreenReset(app)
    output = []
    app.generation = None
    reset.start(after=lambda: output.append(app._driver.written))
    poll = app.scheduled["poll"]
    assert app._turn_tail.flushed == 0 and app._driver.written == ""

    app.generation = 1
    poll()
    assert app._turn_tail.flushed == 1 and app._driver.written.count("\x1b[6n") == 1

    app.generation = None
    app._driver.cursor_reports.append((1, 7))
    poll()
    assert not output
    app.generation = 2
    poll()
    assert app._turn_tail.flushed == 1 and app._driver.written.count("\x1b[6n") == 2
    app._driver.cursor_reports.append((1, 5))
    poll()
    poll()
    assert len(output) == 1 and "\n" * 5 in output[0] and "\n" * 6 not in output[0]
    assert not app.banners
