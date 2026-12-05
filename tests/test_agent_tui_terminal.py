"""Terminal parsing, IME bursts, chat input events and the inline driver."""

from __future__ import annotations

import asyncio
import io
import os
import pty
import sys
import threading
from pathlib import Path
from typing import Any

from textual import events
from textual.drivers.linux_inline_driver import LinuxInlineDriver
from textual.widgets import TextArea

from _agent_tui_harness import (
    FakeTuiSession,
    make_app,
    make_entries,
    wait_until,
)
from snow_agent.core.agent_loop import (
    TurnFinished,
)
from snow_agent.entrypoints import tui
from snow_agent.entrypoints.agent_tui.terminal import (
    EofAwareLinuxInlineDriver,
    ImeAwareXTermParser,
    _DeadTerminalQuiet,
    _filter_ime_burst_events,
    _run_eof_aware_input_thread,
)


def test_launch_non_tty_returns_1_with_error(capsys) -> None:
    code = tui.launch([])
    captured = capsys.readouterr()
    assert code == 1
    assert "agent_chat_not_interactive" in captured.err
    assert "agent run" in captured.err



def test_ime_aware_xterm_parser_sequences() -> None:
    """Verify Kitty associated-text IME commits, release ignore and modifyOtherKeys."""
    parser_cls = ImeAwareXTermParser

    def parse(seq: str) -> list[Any]:
        parser = parser_cls()
        return list(parser.feed(seq)) + list(parser.tick())

    # Kitty Enter carrying Chinese associated text must emit characters, NEVER enter
    chinese_commit = parse("\x1b[13;1;20320:22909u")
    assert [(ev.key, ev.character) for ev in chinese_commit] == [
        ("你", "你"),
        ("好", "好"),
    ]
    assert all(ev.key != "enter" for ev in chinese_commit)

    # Mixed Chinese + ASCII associated text on Enter (no-modifier form)
    mixed_commit = parse("\x1b[13;;20320:97:98u")
    assert [(ev.key, ev.character) for ev in mixed_commit] == [
        ("你", "你"),
        ("a", "a"),
        ("b", "b"),
    ]

    # Standalone Enter sequences still emit enter
    for seq in ("\r", "\x1b[13u", "\x1b[13;1u", "\x1b[13;1;13u", "\x1b[57414u"):
        evts = parse(seq)
        assert [ev.key for ev in evts] == ["enter"], seq

    # Kitty release event is consumed cleanly without error or submit
    assert parse("\x1b[13;1:3u") == []

    # Shift+Enter across Kitty CSI u, KP Enter and XTerm modifyOtherKeys
    for seq in ("\x1b[13;2u", "\x1b[57414;2u", "\x1b[27;2;13~"):
        evts = parse(seq)
        assert [ev.key for ev in evts] == ["shift+enter"], seq

    # Alt+Enter across Kitty and XTerm modifyOtherKeys
    for seq in ("\x1b[13;3u", "\x1b[27;3;13~"):
        evts = parse(seq)
        assert [ev.key for ev in evts] == ["alt+enter"], seq

    # Raw LF and Kitty Ctrl+J parse as ctrl+j, never enter
    for seq in ("\n", "\x1b[106;5u"):
        evts = parse(seq)
        assert [ev.key for ev in evts] == ["ctrl+j"], seq



def test_filter_ime_burst_events_preserves_standalone_enter_and_strips_same_read_leak() -> None:
    parser_cls = ImeAwareXTermParser

    def feed_chunk(chunk: str) -> list[Any]:
        parser = parser_cls()
        return _filter_ime_burst_events(list(parser.feed(chunk)) + list(parser.tick()))

    # Same-read burst: committed text + leaked CR or CSI 13u -> drop trailing enter only
    for burst, expected_text in (
        ("你好\r", "你好"),
        ("你好world\r", "你好world"),
        ("你好\x1b[13u", "你好"),
        ("nihao\r", "nihao"),
    ):
        evts = feed_chunk(burst)
        assert "".join(ev.character for ev in evts) == expected_text
        assert all(ev.key != "enter" for ev in evts)

    # Standalone Enter in the next read submits immediately (no delay / no char-range block)
    assert [ev.key for ev in feed_chunk("\r")] == ["enter"]
    assert [ev.key for ev in feed_chunk("\x1b[13u")] == ["enter"]

    # Bracketed paste stays a single Paste event
    pasted = feed_chunk("\x1b[200~你好\nworld\r\x1b[201~")
    assert len(pasted) == 1 and isinstance(pasted[0], events.Paste)
    assert pasted[0].text == "你好\nworld\r"

    # Shift+Enter following text in one chunk is NOT stripped
    shift_burst = feed_chunk("你好\x1b[13;2u")
    assert [ev.key for ev in shift_burst] == ["你", "好", "shift+enter"]



def test_chat_input_defensively_inserts_printable_enter_event(tmp_path: Path) -> None:
    """Even if a Key('enter', '你') reaches ChatInput directly, it inserts instead of sending."""
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [[TurnFinished("ok", ())]])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            box.post_message(events.Key("enter", "你"))
            box.post_message(events.Key("enter", "好"))
            await pilot.pause()
            assert box.text == "你好"
            assert session.turn_texts == []
            # Subsequent plain Enter sends "你好"
            await pilot.press("enter")
            await wait_until(lambda: not app.turn_running, pilot)
            assert session.turn_texts == ["你好"]

    asyncio.run(scenario())



class _ExitAppProbe:
    """Stand-in for the app side of the driver: records exit() calls."""

    def __init__(self) -> None:
        self.exited = threading.Event()

    def exit(self, *_args: Any, **_kwargs: Any) -> None:
        self.exited.set()


class _DriverProbe:
    """Duck-typed driver carrying only what the shared input loop needs."""

    def __init__(self, fileno: int) -> None:
        self.fileno = fileno
        self.exit_event = threading.Event()
        self._debug = False
        self._app = _ExitAppProbe()
        self.cursor_origin: tuple[int, int] | None = None
        self.events: list[Any] = []

    def process_message(self, event: Any) -> None:
        self.events.append(event)


def _wait_for_events(probe: _DriverProbe, count: int, timeout: float = 3.0) -> None:
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if len(probe.events) >= count:
            return
        time.sleep(0.02)
    raise AssertionError(f"only {len(probe.events)} events arrived; want {count}")


def test_inline_driver_eof_exits_promptly_after_ime_burst_and_enter() -> None:
    """The shared inline input loop: burst-filtered Enter, standalone Enter,
    then a closed pty master ends the loop (no 100% CPU spin)."""
    import termios
    import tty

    master, slave = pty.openpty()
    # mirror the driver's start_application_mode termios patch: without it the
    # pty line discipline would translate CR to LF and mask the burst case
    attrs = termios.tcgetattr(slave)
    attrs[tty.IFLAG] &= ~(termios.ICRNL | termios.INLCR | termios.IGNCR)
    attrs[tty.LFLAG] &= ~(termios.ECHO | termios.ICANON | termios.IEXTEN)
    attrs[tty.CC][termios.VMIN] = 1
    termios.tcsetattr(slave, termios.TCSANOW, attrs)

    probe = _DriverProbe(slave)
    worker = threading.Thread(
        target=_run_eof_aware_input_thread,
        args=(probe,),
        kwargs={"track_cursor_origin": True},
    )
    worker.start()
    try:
        # same-read IME commit + leaked CR: text lands, the trailing enter does not
        os.write(master, "你好\r".encode())
        _wait_for_events(probe, 2)
        assert [ev.character for ev in probe.events] == ["你", "好"]
        assert all(ev.key != "enter" for ev in probe.events)
        # a subsequent standalone Enter read submits immediately
        os.write(master, b"\r")
        _wait_for_events(probe, 3, timeout=5.0)
        assert probe.events[-1].key == "enter"
    finally:
        os.close(master)
    worker.join(timeout=5.0)
    assert not worker.is_alive(), "the inline input loop spun after stdin EOF"
    assert probe.exit_event.is_set()
    assert probe._app.exited.is_set()
    os.close(slave)


def test_inline_driver_writes_to_stdout_and_keeps_upstream_sequences() -> None:
    """Inline output shares stdout with the transcript; upstream start/write
    paths are kept verbatim (Kitty push stays flag 1, no alternate screen)."""
    # the inline driver is still an upstream LinuxInlineDriver; the only
    # local layer is the dead-terminal guard that drops output after stdin EOF
    assert issubclass(EofAwareLinuxInlineDriver, LinuxInlineDriver)
    assert EofAwareLinuxInlineDriver.__mro__[1] is _DeadTerminalQuiet
    # the inline start mode hard-codes the Kitty flag-1 push and never opens
    # the alternate screen; we must not intercept or replace it
    assert (
        EofAwareLinuxInlineDriver.start_application_mode
        is LinuxInlineDriver.start_application_mode
    )

    async def build() -> EofAwareLinuxInlineDriver:
        return EofAwareLinuxInlineDriver(object(), mouse=False)

    driver = asyncio.run(build())
    assert driver._file is sys.__stdout__
    # mouse=False: no mouse sequences. mouse=True: button clicks only.
    buffer = io.StringIO()
    driver._file = buffer
    driver._enable_mouse_support()
    driver._disable_mouse_support()
    assert buffer.getvalue() == ""
    driver._mouse = True
    driver._enable_mouse_support()
    enabled = buffer.getvalue()
    assert "\x1b[?1000h" in enabled and "\x1b[?1006h" in enabled
    assert "\x1b[?1003h" not in enabled and "\x1b[?1015h" not in enabled
    buffer.seek(0)
    buffer.truncate(0)
    # while the terminal is alive the write path passes data through verbatim
    driver.write("plain text")
    driver.flush()
    assert buffer.getvalue() == "plain text"
    # once the input loop observed EOF, writes and flushes are dropped
    # instead of raising EIO out of the shutdown path
    driver._note_terminal_dead()
    driver.write("more")
    driver.flush()
    assert buffer.getvalue() == "plain text"
