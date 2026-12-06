"""XTerm/Kitty input, IME event handling, terminal EOF and the inline driver."""

from __future__ import annotations

import os
import re
import selectors
import sys
from collections import deque
from codecs import getincrementaldecoder
from typing import Any

from textual import events
from textual._keyboard_protocol import FUNCTIONAL_KEYS, MODIFIER_FUNCTIONAL_KEYS
from textual._loop import loop_last
from textual._parser import ParseError
from textual._xterm_parser import SPECIAL_KEY_TO_CHARACTER, XTermParser, _re_extended_key
from textual.drivers.linux_driver import LinuxDriver
from textual.drivers.linux_inline_driver import LinuxInlineDriver
from textual.keys import KEY_NAME_REPLACEMENTS, Keys, _character_to_key

#: Kitty keyboard protocol push sequence matcher; overridden to flag 1
#: (disambiguate escape codes) so Shift+Enter/Esc stay distinct without
#: enabling REPORT_ALL_KEYS which interferes with terminal IME composition.
_KITTY_PUSH_RE = re.compile(r"^\x1b\[>\d+u$")
_KITTY_DISAMBIGUATE_SEQ = "\x1b[>1u"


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

        # Normalize XTerm modifyOtherKeys: CSI 27;<mod>;<key>~
        if end == "~" and codepoint == 27 and text_str.isdecimal():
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
                    if modifier == "alt" and text is not None:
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
                for event in _filter_ime_burst_events(list(feed(unicode_data))):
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


class EofAwareLinuxDriver(_DeadTerminalQuiet, LinuxDriver):
    """Full-screen driver with EOF exit, disambiguate-only Kitty mode and IME guard.

    During ``start_application_mode``, the Kitty keyboard protocol push is
    narrowed from flag 25 (which enables ``REPORT_ALL_KEYS``) to flag 1
    (``DISAMBIGUATE_ESCAPE_CODES``), preserving ``Shift+Enter`` / ``Esc``
    disambiguation while keeping IME composition on the terminal's normal
    text path.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._intercept_kitty_push = False

    def start_application_mode(self) -> None:
        self._intercept_kitty_push = True
        try:
            super().start_application_mode()
        finally:
            self._intercept_kitty_push = False

    def write(self, data: str) -> None:
        if self._intercept_kitty_push and _KITTY_PUSH_RE.match(data):
            data = _KITTY_DISAMBIGUATE_SEQ
        super().write(data)

    def run_input_thread(self) -> None:
        _run_eof_aware_input_thread(self)


class EofAwareLinuxInlineDriver(_DeadTerminalQuiet, LinuxInlineDriver):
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

    def run_input_thread(self) -> None:
        _run_eof_aware_input_thread(self, track_cursor_origin=True)
