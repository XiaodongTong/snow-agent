"""Windows Terminal / ConPTY driver. Console APIs are loaded only on Windows."""

from __future__ import annotations

import codecs
import ctypes as ct
import os
import sys
import threading
from contextlib import suppress

from textual import events
from textual.driver import Driver
from textual.geometry import Size

from ...core.errors import SnowError
from .terminal_common import (
    ImeAwareXTermParser,
    _filter_ime_burst_events,
    _InlineReports,
    _terminal_image_paste,
)

_WORD = ct.c_uint16
_DWORD = ct.c_uint32


class _Key(ct.Structure):
    _fields_ = [
        ("down", _DWORD),
        ("repeat", _WORD),
        ("vk", _WORD),
        ("scan", _WORD),
        ("char", _WORD),
        ("modifiers", _DWORD),
    ]


class _Record(ct.Structure):
    # KEY_EVENT_RECORD is the largest member of INPUT_RECORD.Event.
    _fields_ = [("kind", _WORD), ("key", _Key)]


class _BufferInfo(ct.Structure):
    _fields_ = [
        ("size", ct.c_short * 2),
        ("cursor", ct.c_short * 2),
        ("attributes", _WORD),
        ("left", ct.c_short),
        ("top", ct.c_short),
        ("right", ct.c_short),
        ("bottom", ct.c_short),
        ("maximum", ct.c_short * 2),
    ]

    @property
    def viewport(self):
        return self.right - self.left + 1, self.bottom - self.top + 1


class _Console:
    def __init__(self):
        import msvcrt

        self.api = ct.WinDLL("kernel32", use_last_error=True)
        self.input = ct.c_void_p(msvcrt.get_osfhandle(sys.__stdin__.fileno()))
        self.output = ct.c_void_p(msvcrt.get_osfhandle(sys.__stdout__.fileno()))
        self.before = None

    def _mode(self, handle):
        mode = _DWORD()
        if not self.api.GetConsoleMode(handle, ct.byref(mode)):
            raise ct.WinError(ct.get_last_error())
        return mode.value

    def enable(self):
        api = self.api
        stdin, stdout = self._mode(self.input), self._mode(self.output)
        self.before = stdin, stdout, api.GetConsoleCP(), api.GetConsoleOutputCP()
        # PROCESSED_OUTPUT | VIRTUAL_TERMINAL_PROCESSING, then VT_INPUT |
        # WINDOW_INPUT | EXTENDED_FLAGS (no echo, line processing or QuickEdit).
        if not (
            api.SetConsoleMode(self.output, stdout | 5)
            and api.SetConsoleMode(self.input, 0x288)
            and api.SetConsoleCP(65001)
            and api.SetConsoleOutputCP(65001)
        ):
            self.restore()
            raise OSError("VT processing is unavailable")

    def restore(self):
        if self.before is not None:
            stdin, stdout, cp, out_cp = self.before
            self.before = None
            self.api.SetConsoleMode(self.input, stdin)
            self.api.SetConsoleMode(self.output, stdout)
            self.api.SetConsoleCP(cp)
            self.api.SetConsoleOutputCP(out_cp)

    def viewport(self):
        info = _BufferInfo()
        if self.api.GetConsoleScreenBufferInfo(self.output, ct.byref(info)):
            return info.viewport
        return tuple(os.get_terminal_size(sys.__stdout__.fileno()))

    def read(self):
        handles = (ct.c_void_p * 1)(self.input)
        result = self.api.WaitForMultipleObjects(1, handles, False, 100)
        if result == 258:  # WAIT_TIMEOUT
            return []
        if result != 0:  # includes WAIT_FAILED
            raise EOFError
        records = (_Record * 1024)()
        count = _DWORD()
        if not self.api.ReadConsoleInputW(self.input, records, len(records), ct.byref(count)):
            raise EOFError
        if not count.value:
            raise EOFError
        return records[: count.value]


def _enable_console():
    try:
        console = _Console()
        console.enable()
        return console
    except (OSError, AttributeError, ValueError) as exc:
        raise SnowError(
            "terminal_unsupported",
            "Interactive chat requires a VT-capable console.",
            next_steps=("Run Snow in Windows Terminal with PowerShell.",),
        ) from exc


def check_terminal() -> None:
    _enable_console().restore()


class EofAwareWindowsDriver(_InlineReports, Driver):
    """Full-screen setup. The chat variant shares input and retains scrollback."""

    is_inline = False
    _terminal_dead = False

    def __init__(self, app, *, debug=False, mouse=False, size=None):
        super().__init__(app, debug=debug, mouse=False, size=size)
        self._file = sys.__stdout__
        self._console = None
        self._thread = None
        self.exit_event = threading.Event()
        self._init_reports()

    def _get_terminal_size(self):
        if self._console:
            with suppress(OSError, ValueError):
                return self._console.viewport()
        return self._size or (80, 24)

    def _send_size(self):
        size = Size(*self._viewport)
        self.send_message(events.Resize(size, size))

    def start_application_mode(self):
        self._console = _enable_console()
        try:
            self.exit_event.clear()
            self._viewport = self._get_terminal_size()
            self.write(
                ("" if self.is_inline else "\x1b[?1049h")
                + "\x1b[?25l\x1b[?1004h\x1b[>1u\x1b[>4;2m\x1b[?2004h\x1b[?2026$p"
            )
            self.flush()
            self._send_size()
            self._thread = threading.Thread(target=self.run_input_thread, daemon=True)
            self._thread.start()
        except BaseException:
            self.close()
            raise

    def exit_on_input_end(self):
        self.exit_event.set()
        if not self._terminal_dead:
            self._terminal_dead = True
            with suppress(RuntimeError):
                self._loop.call_soon_threadsafe(self._app.exit)

    def write(self, data):
        if not self._terminal_dead:
            try:
                self._file.write(data)
            except (OSError, ValueError):
                self.exit_on_input_end()

    def flush(self):
        if not self._terminal_dead:
            try:
                self._file.flush()
            except (OSError, ValueError):
                self.exit_on_input_end()

    def disable_input(self):
        self.exit_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=0.3)
        self._cancel_reports()

    def stop_application_mode(self):
        if self._console is None:
            return
        try:
            self.disable_input()
            self.write(
                "\x1b[?2004l\x1b[<u\x1b[>4m\x1b[J\x1b[?25h\x1b[?1004l"
                + ("" if self.is_inline else "\x1b[?1049l")
            )
            self.flush()
        finally:
            self._console.restore()
            self._console = None

    def close(self):
        self.stop_application_mode()

    def _take(self, event):
        if self.is_inline and isinstance(event, events.CursorPosition):
            self.cursor_origin = (event.x, event.y)
            self.cursor_reports.append(self.cursor_origin)
            self._notify_cursor_report(self.cursor_origin)
        else:
            self.process_message(event)

    def run_input_thread(self):
        parser = ImeAwareXTermParser(self._debug)
        decoder = codecs.getincrementaldecoder("utf-16-le")("replace")
        pending = bytearray()

        def flush():
            text = decoder.decode(pending)
            pending.clear()
            if text:
                batch = _filter_ime_burst_events(list(parser.feed(text)))
                for event in _terminal_image_paste(batch):
                    self._take(event)

        try:
            while not self.exit_event.is_set():
                resized = False
                for record in self._console.read():
                    if record.kind == 4:  # WINDOW_BUFFER_SIZE_EVENT
                        resized = True
                    if record.kind != 1 or not record.key.down:
                        continue
                    key = record.key
                    if key.vk in (9, 13) and (key.modifiers & 0x1F) == 0x10:
                        flush()
                        name = "shift+enter" if key.vk == 13 else "shift+tab"
                        self._take(events.Key(name, None))
                    elif key.char:
                        # ConPTY and IMEs may set vk=0 with lock bits still set.
                        pending.extend(key.char.to_bytes(2, "little") * max(key.repeat, 1))
                flush()
                for event in parser.tick():
                    self._take(event)
                if resized and (size := self._get_terminal_size()) != self._viewport:
                    self._viewport = size
                    if self.is_inline:
                        self._loop.call_soon_threadsafe(self._schedule_resize)
                    else:
                        self._send_size()
        except (EOFError, OSError, RuntimeError):
            self.exit_on_input_end()


class EofAwareWindowsInlineDriver(EofAwareWindowsDriver):
    is_inline = True
