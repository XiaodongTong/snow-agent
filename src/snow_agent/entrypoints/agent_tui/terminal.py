"""XTerm/Kitty input, IME event handling, terminal EOF and the inline driver."""

from __future__ import annotations

import asyncio
import os
import re
import selectors
import signal
import sys
from codecs import getincrementaldecoder
from collections import deque
from collections.abc import Callable
from typing import Any

from textual import events
from textual._keyboard_protocol import FUNCTIONAL_KEYS, MODIFIER_FUNCTIONAL_KEYS
from textual._loop import loop_last
from textual._parser import ParseError
from textual._xterm_parser import SPECIAL_KEY_TO_CHARACTER, XTermParser, _re_extended_key
from textual.drivers.linux_driver import LinuxDriver
from textual.drivers.linux_inline_driver import LinuxInlineDriver
from textual.keys import KEY_NAME_REPLACEMENTS, Keys, _character_to_key

from .clipboard import terminal_image_path

#: Kitty keyboard protocol push sequence matcher; overridden to flag 1
#: (disambiguate escape codes) so Shift+Enter/Esc stay distinct without
#: enabling REPORT_ALL_KEYS which interferes with terminal IME composition.
_KITTY_PUSH_RE = re.compile(r"^\x1b\[>\d+u$")
_KITTY_DISAMBIGUATE_SEQ = "\x1b[>1u"
_KITTY_POP_SEQ = "\x1b[<u"
#: xterm modifyOtherKeys level 2, raised and reset next to the Kitty push.
#: tmux drops ``CSI >1u`` as an unknown sequence and only reports a modified
#: Enter as ``CSI 27;<mod>;13~`` once the application raised this mode.
_MODIFY_OTHER_KEYS_SEQ = "\x1b[>4;2m"
_MODIFY_OTHER_KEYS_RESET = "\x1b[>4m"
# The grid can reflow continuously while the PTY reports only one size
# per quarter second (observed under tmux). Wait out that interval before
# asking for the post-reflow cursor. Each SIGWINCH freezes output immediately.
_RESIZE_DEBOUNCE_SECONDS = 0.27


def _apple_terminal_shift_reader() -> Callable[[], bool] | None:
    """Terminal.app can send the same CR for Return and Shift+Return.

    Only a direct local terminal shares our Mac's modifier state. Load the
    framework before the first key so the lookup doesn't delay sampling.
    """
    if (
        sys.platform != "darwin"
        or os.environ.get("TERM_PROGRAM") != "Apple_Terminal"
        or any(os.environ.get(name) for name in ("SSH_TTY", "SSH_CONNECTION", "TMUX", "STY"))
    ):
        return None
    try:
        import ctypes

        core = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        flags = core.CGEventSourceFlagsState
        flags.argtypes = [ctypes.c_int32]
        flags.restype = ctypes.c_uint64
    except (ImportError, OSError, AttributeError):
        return None

    def shift_down() -> bool:
        # Combined session state, kCGEventFlagMaskShift. Ignore Caps Lock.
        return bool(flags(0) & (1 << 17))

    return shift_down


def _filter_ime_burst_events(batch: list[Any]) -> list[Any]:
    """Suppress a leaked trailing Enter bundled in the same read as committed text.

    When a terminal / IME commits composition text and also leaks CR or
    ``CSI 13u`` in the same ``os.read()`` chunk (outside bracketed paste), the
    chunk parses to printable text ``Key`` events followed by a single trailing
    ``Key(key="enter")``. Dropping only that trailing ``enter`` preserves all
    committed characters without using character-range heuristics or arbitrary
    delays; a subsequent standalone Enter read submits immediately.
    """
    if len(batch) < 2:
        return batch
    last = batch[-1]
    if (
        getattr(last, "key", None) == "enter"
        and not getattr(last, "is_printable", False)
        and all(
            getattr(ev, "is_printable", False) and isinstance(getattr(ev, "character", None), str)
            for ev in batch[:-1]
        )
    ):
        return batch[:-1]
    return batch


def _terminal_image_paste(batch: list[Any]) -> list[Any]:
    """Some terminals write the generated path without bracketed-paste framing."""
    if len(batch) > 1 and all(isinstance(e, events.Key) and e.is_printable for e in batch):
        text = "".join(e.character for e in batch)
        if terminal_image_path(text) is not None:
            return [events.Paste(text)]
    return batch


class ImeAwareXTermParser(XTermParser):
    """XTerm/Kitty parser that preserves IME text and modifyOtherKeys Enter.

    Fixes three terminal-input hazards in upstream ``XTermParser``:
    1. Kitty ``CSI 13;...;<codepoints>u`` (Enter carrying associated
       printable IME text) emits text characters instead of ``enter``.
    2. Kitty key-release events (``:<event_type>`` == ``3``) emit
       ``Keys.Ignore`` instead of raising ``ValueError``.
    3. XTerm ``modifyOtherKeys`` sequences for Enter (``CSI 27;<mod>;13~``)
       normalize to ``shift+enter`` / ``alt+enter`` / ``ctrl+enter``.
    """

    def _parse_extended_key(self, sequence: str) -> list[events.Key] | None:
        # Legacy Meta+Return (also Shift+Return on some Macs). Textual
        # otherwise replays the CR as a plain Enter after the Esc timeout.
        if sequence == "\x1b\r":
            return [events.Key("alt+enter", None)]
        if (match := _re_extended_key.fullmatch(sequence)) is None:
            return None

        codes, end = match.groups(default="")
        codepoint_str, modifiers_str, text_str, *_ = codes.split(";") + ["", "", ""]

        codepoint_part = codepoint_str.partition(":")[0]
        mod_part, _, event_type = modifiers_str.partition(":")
        if event_type == "3":
            # Kitty key-release event: consume cleanly without firing actions.
            return [events.Key(Keys.Ignore, sequence)]

        try:
            codepoint = int(codepoint_part or "1")
            modifiers = int(mod_part or "0")
        except ValueError:
            return None

        # Normalize XTerm modifyOtherKeys: CSI 27;<mod>;<key>~. Its last
        # parameter is the unshifted key code rather than text, so a key that
        # is not remapped must keep its Alt modifier below.
        modify_other_keys = end == "~" and codepoint == 27 and text_str.isdecimal()
        if modify_other_keys:
            mapped_cp = int(text_str)
            if mapped_cp in (9, 13, 27, 127):
                codepoint = mapped_cp
                end = "u"
                text_str = ""

        key_events: list[events.Key] = []
        functional = FUNCTIONAL_KEYS.get(f"{codepoint}{end}", "")

        for text in self._parse_colon_codepoints(text_str):
            if (
                functional
                and text is not None
                and text.isprintable()
                and text not in ("\r", "\n", "\t")
            ):
                name = _character_to_key(text) if not text.isalnum() else text
                name = KEY_NAME_REPLACEMENTS.get(name, name)
                key_events.append(events.Key(name, text))
                continue

            if not (key := functional):
                key = _character_to_key(text if text else chr(codepoint))

            key_tokens: list[str] = []
            if modifiers and key not in MODIFIER_FUNCTIONAL_KEYS and text_str is not None:
                modifier_bits = modifiers - 1
                mod_names = ("alt", "ctrl", "super", "hyper", "meta")
                if modifier_bits & 1 and (text is None or text.isspace()):
                    key_tokens.append("shift")
                for bit, modifier in enumerate(mod_names, 1):
                    if modifier == "alt" and text is not None and not modify_other_keys:
                        continue
                    if modifier_bits & (1 << bit):
                        key_tokens.append(modifier)

            key_tokens.sort()
            if key is not None:
                key_tokens.append(key)
            key_events.append(
                events.Key(
                    "+".join(key_tokens),
                    text or (None if modifiers else SPECIAL_KEY_TO_CHARACTER.get(key, None)),
                )
            )
        return key_events


def _quarantine_dead_tty_fds(dead_fd: int) -> None:
    """Repoint the std fds that are the dead terminal itself at devnull.

    Bytes accepted into Python's stdout buffer just before the terminal died
    stay pending there (a failed flush does not clear the buffer), and the
    interpreter's finalization flush of ``sys.stdout`` bypasses every
    Python-level wrapper - failing on the dead slave with EIO, which turns
    the clean disconnect exit into exit status 120. Redirecting the matching
    fds at devnull makes the pending flush - and all later writes from any
    thread, including CPython's - succeed while discarding the stale bytes.

    Only fds referring to the same device inode as ``dead_fd`` are
    redirected: an unrelated stdout (a pipe, a file, another terminal) keeps
    its output. In-process harnesses that drive the input loop against a
    private pseudo-terminal therefore stay unaffected.
    """
    try:
        dead = os.fstat(dead_fd)
        devnull = os.open(os.devnull, os.O_WRONLY)
    except OSError:
        return
    try:
        for fd in (1, 2):
            try:
                target = os.fstat(fd)
            except OSError:
                continue
            if (target.st_dev, target.st_ino) == (dead.st_dev, dead.st_ino):
                os.dup2(devnull, fd)
    finally:
        os.close(devnull)


class _DeadTerminalQuiet:
    """Drop driver writes and flushes once the terminal went away.

    When stdin reaches EOF (pseudo-terminal master closed) every further
    write to the slave fails with ``OSError(EIO)``. Textual's inline
    shutdown flushes unconditionally, which would turn the clean
    disconnect exit into a traceback plus exit status 120 (CPython's
    failed-final-std-flush status). Once the input loop observed the dead
    descriptor, output is silently skipped instead - and the std fds that
    are the dead terminal are quarantined into devnull, so not even the
    interpreter's final flush of pending buffered bytes can fail.
    """

    _terminal_dead: bool = False

    def _note_terminal_dead(self) -> None:
        self._terminal_dead = True

    def _quarantine_dead_terminal(self) -> None:
        """Repoint the std fds that are the dead terminal at devnull."""
        _quarantine_dead_tty_fds(self.fileno)

    def write(self, data: str) -> None:
        if self._terminal_dead:
            return
        try:
            super().write(data)
        except OSError:
            self._note_terminal_dead()
            self._quarantine_dead_terminal()

    def flush(self) -> None:
        if self._terminal_dead:
            return
        try:
            super().flush()
        except OSError:
            self._note_terminal_dead()
            self._quarantine_dead_terminal()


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


class _ExtendedKeyModes:
    """Raises xterm modifyOtherKeys level 2 together with the Kitty push.

    Upstream pushes Kitty flag 1 alone. Kitty terminals ignore the second
    mode or keep Kitty on top of it; tmux, which drops ``CSI >1u`` as an
    unknown sequence, only forwards a modified Enter as ``CSI 27;<mod>;13~``
    instead of a bare byte once the application raised this mode.
    """

    _intercept_key_modes = False

    def start_application_mode(self) -> None:
        self._intercept_key_modes = True
        try:
            super().start_application_mode()
        finally:
            self._intercept_key_modes = False

    def stop_application_mode(self) -> None:
        self._intercept_key_modes = True
        try:
            super().stop_application_mode()
        finally:
            self._intercept_key_modes = False

    def write(self, data: str) -> None:
        if self._intercept_key_modes:
            if _KITTY_PUSH_RE.match(data):
                data = _KITTY_DISAMBIGUATE_SEQ + _MODIFY_OTHER_KEYS_SEQ
            elif data == _KITTY_POP_SEQ:
                data = _KITTY_POP_SEQ + _MODIFY_OTHER_KEYS_RESET
        super().write(data)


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
    _ExtendedKeyModes, _DeadTerminalQuiet, LinuxInlineDriver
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
        #: The latest cursor position reports, oldest first.
        self.cursor_reports: deque[tuple[int, int]] = deque(maxlen=8)
        self._resize_handle: asyncio.TimerHandle | None = None
        self._cursor_waiters: list[tuple[int, asyncio.Future[int]]] = []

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

    def _schedule_resize(self) -> None:
        if self._terminal_dead or self.exit_event.is_set():
            return
        begin = getattr(self._app, "_begin_terminal_resize", None)
        if callable(begin):
            begin()
        if self._resize_handle is not None:
            self._resize_handle.cancel()
        self._resize_handle = self._loop.call_later(
            _RESIZE_DEBOUNCE_SECONDS, self._fire_resize
        )

    def _fire_resize(self) -> None:
        self._resize_handle = None
        if self._terminal_dead or self.exit_event.is_set():
            return
        commit = getattr(self._app, "_commit_terminal_resize", None)
        if callable(commit):
            commit(self)

    def _notify_cursor_report(self, report: tuple[int, int]) -> None:
        try:
            self._loop.call_soon_threadsafe(self._resolve_cursor_waiters, report)
        except RuntimeError:
            pass

    def _resolve_cursor_waiters(self, report: tuple[int, int]) -> None:
        col, row = report
        remaining: list[tuple[int, asyncio.Future[int]]] = []
        for target_col, future in self._cursor_waiters:
            if future.done():
                continue
            if col == target_col:
                future.set_result(row)
            else:
                remaining.append((target_col, future))
        self._cursor_waiters = remaining

    async def query_cursor_row(self, query_col: int, *, timeout: float = 0.08) -> int | None:
        """Query the terminal's current 0-based cursor row using ``query_col``."""
        if self._terminal_dead or self.exit_event.is_set():
            return None
        self.cursor_reports.clear()
        future: asyncio.Future[int] = self._loop.create_future()
        self._cursor_waiters.append((query_col, future))
        move = f"\x1b[{query_col}C" if query_col > 0 else ""
        self.write(f"\r{move}\x1b[6n\r")
        self.flush()
        try:
            return await asyncio.wait_for(future, timeout=timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            return next((row for col, row in self.cursor_reports if col == query_col), None)
        finally:
            self._cursor_waiters = [item for item in self._cursor_waiters if item[1] is not future]

    def disable_input(self) -> None:
        if self._resize_handle is not None:
            self._resize_handle.cancel()
            self._resize_handle = None
        for _col, future in self._cursor_waiters:
            if not future.done():
                future.cancel()
        self._cursor_waiters.clear()
        super().disable_input()

    def run_input_thread(self) -> None:
        _run_eof_aware_input_thread(self, track_cursor_origin=True)
