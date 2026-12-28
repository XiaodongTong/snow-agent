"""XTerm/Kitty input, IME event handling, terminal EOF and the inline driver."""

from __future__ import annotations

import os
import selectors
import signal
import sys
from codecs import getincrementaldecoder
from typing import Any

from textual import events
from textual._loop import loop_last
from textual._parser import ParseError

from .terminal_common import (
    _RESIZE_DEBOUNCE_SECONDS as _RESIZE_DEBOUNCE_SECONDS,
)
from .terminal_common import (
    ImeAwareXTermParser,
    _apple_terminal_shift_reader,
    _DeadTerminalQuiet,
    _ExtendedKeyModes,
    _filter_ime_burst_events,
    _InlineReports,
    _terminal_image_paste,
)


def _run_eof_aware_input_thread(driver: Any, *, track_cursor_origin: bool = False) -> None:
    """Shared input loop for the full-screen and inline Linux drivers.

    Upstream treats an empty stdin read as "no data this turn" and keeps
    polling: once the pseudo-terminal master is closed (or stdin reaches
    EOF), ``select`` reports the descriptor readable forever while every
    read returns ``b""``, so the input thread spins at 100% CPU and the
    app never exits. This loop exits the app on the empty read or on a
    terminal read that fails with an I/O error.

    Every read chunk runs through :func:`_filter_ime_burst_events` so a
    trailing Enter leaked in the same read as committed text does not
    submit prematurely, and keys parse through :class:`ImeAwareXTermParser`.
    Inline drivers pass ``track_cursor_origin`` so cursor-position reports
    update ``cursor_origin`` (used by inline repaints) instead of reaching
    the app; the full-screen driver forwards every event unchanged. The
    latest reports also stay in ``cursor_reports``: a repaint's report can
    overwrite ``cursor_origin`` before its reader gets to run.
    """
    selector = selectors.SelectSelector()
    selector.register(driver.fileno, selectors.EVENT_READ)
    fileno = driver.fileno
    EVENT_READ = selectors.EVENT_READ
    parser = ImeAwareXTermParser(driver._debug)
    shift_down = _apple_terminal_shift_reader() if track_cursor_origin else None
    feed = parser.feed
    tick = parser.tick
    decode = getincrementaldecoder("utf-8")().decode
    read = os.read

    def exit_on_input_end() -> None:
        note_dead = getattr(driver, "_note_terminal_dead", None)
        if callable(note_dead):
            note_dead()
        quarantine = getattr(driver, "_quarantine_dead_terminal", None)
        if callable(quarantine):
            quarantine()
        driver.exit_event.set()
        try:
            driver._app.exit()
        except Exception:  # noqa: BLE001 - teardown races are harmless
            pass

    def take(event: Any) -> None:
        if track_cursor_origin and isinstance(event, events.CursorPosition):
            driver.cursor_origin = (event.x, event.y)
            driver.cursor_reports.append(driver.cursor_origin)
            notify = getattr(driver, "_notify_cursor_report", None)
            if callable(notify):
                notify(driver.cursor_origin)
        else:
            driver.process_message(event)

    def process_selector_events(selector_events, final=False):
        for last, (_key, mask) in loop_last(selector_events):
            if mask & EVENT_READ:
                try:
                    chunk = read(fileno, 1024 * 4)
                except OSError:
                    if not final:
                        exit_on_input_end()
                    return
                unicode_data = decode(chunk, final=final and last)
                if not unicode_data:
                    if not final:
                        exit_on_input_end()
                    break
                batch = _filter_ime_burst_events(list(feed(unicode_data)))
                if track_cursor_origin:
                    # Only reinterpret a standalone CR after parsing. A CR
                    # read inside a bracketed paste belongs to the paste.
                    if (
                        shift_down is not None
                        and chunk == b"\r"
                        and len(batch) == 1
                        and isinstance(batch[0], events.Key)
                        and batch[0].key == "enter"
                        and shift_down()
                    ):
                        batch = [events.Key("shift+enter", None)]
                    batch = _terminal_image_paste(batch)
                for event in batch:
                    take(event)
        for event in tick():
            take(event)

    try:
        while not driver.exit_event.is_set():
            process_selector_events(selector.select(0.1))
        selector.unregister(driver.fileno)
        process_selector_events(selector.select(0.1), final=True)
    finally:
        selector.close()
        try:
            for _rest in feed(""):
                pass
        except (EOFError, ParseError):
            pass


if sys.platform != "win32":
    from textual.drivers.linux_driver import LinuxDriver
    from textual.drivers.linux_inline_driver import LinuxInlineDriver

    class EofAwareLinuxDriver(_ExtendedKeyModes, _DeadTerminalQuiet, LinuxDriver):
        """Full-screen driver with EOF exit, disambiguate-only Kitty mode and IME guard.

        During ``start_application_mode``, the Kitty keyboard protocol push is
        narrowed from flag 25 (which enables ``REPORT_ALL_KEYS``) to flag 1
        (``DISAMBIGUATE_ESCAPE_CODES``), preserving ``Shift+Enter`` / ``Esc``
        disambiguation while keeping IME composition on the terminal's normal
        text path.
        """

        def run_input_thread(self) -> None:
            _run_eof_aware_input_thread(self)


    class EofAwareLinuxInlineDriver(
        _ExtendedKeyModes, _DeadTerminalQuiet, _InlineReports, LinuxInlineDriver
    ):
        """Inline driver for the transcript-in-scrollback chat.

        Upstream's inline driver already pushes Kitty flag 1, bracketed paste
        and focus events and never enters the alternate screen; this subclass
        only redirects the output stream to ``sys.__stdout__`` (the transcript
        and the live region must share one stream) and swaps in the shared
        EOF-exiting, IME-aware input loop. Mouse support is never enabled:
        the wheel keeps scrolling the terminal's own scrollback.
        """

        def __init__(self, app: Any, *, debug: bool = False, mouse: bool = True, size=None) -> None:
            # Mouse reporting stays off whatever the caller asks. While it is on,
            # the terminal hands drags and the wheel to the app, so selecting and
            # copying text and scrolling the scrollback all stop working.
            super().__init__(app, debug=debug, mouse=False, size=size)
            self._file = sys.__stdout__
            self._init_reports()

        def _get_terminal_size(self) -> tuple[int, int]:
            """Read kernel PTY size directly so stale COLUMNS/LINES env vars never shadow resize."""
            for stream_fd in (getattr(self._file, "fileno", lambda: -1), lambda: self.fileno):
                try:
                    fd = stream_fd()
                    if fd >= 0:
                        cols, rows = os.get_terminal_size(fd)
                        if cols > 0 and rows > 0:
                            return cols, rows
                except (OSError, ValueError, AttributeError):
                    continue
            return super()._get_terminal_size()

        def start_application_mode(self) -> None:
            super().start_application_mode()
            # Replace upstream's SIGWINCH handler, which emits CSI 2J and posts
            # stale Resize events captured at signal delivery time.
            signal.signal(signal.SIGWINCH, self._on_sigwinch)

        def _on_sigwinch(self, _signum: int, _stack: Any) -> None:
            try:
                self._loop.call_soon_threadsafe(self._schedule_resize)
            except RuntimeError:
                pass

        def run_input_thread(self) -> None:
            _run_eof_aware_input_thread(self, track_cursor_origin=True)


def build_inline_driver(app, **options):
    if sys.platform == "win32":
        from .terminal_win import EofAwareWindowsInlineDriver
        return EofAwareWindowsInlineDriver(app, **options)
    return EofAwareLinuxInlineDriver(app, **options)


def build_fullscreen_driver_class() -> type:
    if sys.platform == "win32":
        from .terminal_win import EofAwareWindowsDriver
        return EofAwareWindowsDriver
    return EofAwareLinuxDriver
