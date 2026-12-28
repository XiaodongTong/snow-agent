"""Terminal parsing, IME bursts, chat input events and the inline driver."""

from __future__ import annotations

import asyncio
import io
import os
import signal
import sys
import threading
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from rich.console import Console
from rich.segment import Segment
from rich.style import Style
from textual import events
from textual._compositor import InlineUpdate
from textual.geometry import Offset
from textual.strip import Strip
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
from snow_agent.entrypoints.agent_tui.inline_resize import (
    Control_move,
    FrameSnapshot,
    cursor_sub_row,
    erase_live_region_sequence,
    live_region_rows,
    render_inline_update,
    rows_above_cursor,
    scrolled_block_prefix,
    trim_strip_trailing_spaces,
    wrapped_row_count,
)
from snow_agent.entrypoints.agent_tui.terminal import (
    _RESIZE_DEBOUNCE_SECONDS,
    ImeAwareXTermParser,
    _apple_terminal_shift_reader,
    _DeadTerminalQuiet,
    _ExtendedKeyModes,
    _filter_ime_burst_events,
    _run_eof_aware_input_thread,
)

if os.name == "posix":
    import pty

    from textual.drivers.linux_inline_driver import LinuxInlineDriver

    from snow_agent.entrypoints.agent_tui.terminal import (
        EofAwareLinuxDriver,
        EofAwareLinuxInlineDriver,
    )

_posix = pytest.mark.skipif(os.name != "posix", reason="POSIX terminal driver and PTY")


def test_launch_non_tty_returns_1_with_error(capsys) -> None:
    code = tui.launch([])
    captured = capsys.readouterr()
    assert code == 1
    assert "agent_chat_not_interactive" in captured.err
    assert "agent run" in captured.err


@pytest.fixture
def typed_terminal(monkeypatch):
    """stdin on a PTY slave; TIOCSTI calls are recorded instead of performed."""
    import fcntl
    import termios
    from types import SimpleNamespace

    master, slave = pty.openpty()
    state = SimpleNamespace(typed=[], echo_during=[], error=None)

    def record(fd: int, request: int, arg: bytes) -> None:
        if state.error is not None:
            raise state.error
        state.typed.append((fd, request, arg))
        state.echo_during.append(bool(termios.tcgetattr(slave)[3] & termios.ECHO))

    monkeypatch.setattr(fcntl, "ioctl", record)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(fileno=lambda: slave))
    yield slave, state
    os.close(master)
    os.close(slave)


def _typed(state: Any) -> bytes:
    return b"".join(arg for _, _, arg in state.typed)


@_posix
def test_follow_exit_cwd_types_cd_for_the_shell(typed_terminal, capsys) -> None:
    import termios

    from snow_agent.core.exit_cwd import follow_exit_cwd

    slave, state = typed_terminal
    started, final = Path("/where/started"), Path("/where/the chat ended 目录")
    assert follow_exit_cwd(started, started) is False
    assert state.typed == [] and capsys.readouterr().out == ""

    assert follow_exit_cwd(started, final) is True
    assert _typed(state) == "cd '/where/the chat ended 目录'\n".encode()
    assert {fd for fd, _, _ in state.typed} == {slave}
    assert {request for _, request, _ in state.typed} == {termios.TIOCSTI}
    # One byte per call keeps multi-byte path names whole; nothing is echoed.
    assert all(len(arg) == 1 for _, _, arg in state.typed)
    assert state.echo_during == [False] * len(state.typed)
    assert termios.tcgetattr(slave)[3] & termios.ECHO
    assert capsys.readouterr().out == ""


@_posix
def test_follow_exit_cwd_prints_cd_when_the_terminal_refuses_input(
    typed_terminal, capsys
) -> None:
    import errno
    import termios

    from snow_agent.core.exit_cwd import follow_exit_cwd

    slave, state = typed_terminal
    state.error = OSError(errno.EPERM, "not the controlling terminal")
    final = Path("/where/the chat ended")
    assert follow_exit_cwd(Path("/where/started"), final) is False
    assert capsys.readouterr().out == (
        "To stay in the chat's workspace, run: cd '/where/the chat ended'\n"
    )
    assert termios.tcgetattr(slave)[3] & termios.ECHO


@_posix
def test_launch_types_the_chat_workspace_after_the_app_closes(
    typed_terminal, tmp_path, monkeypatch
) -> None:
    """The final workspace is typed once the app and the runtime are closed."""
    from types import SimpleNamespace

    from snow_agent.core import agent_models, chat_connection
    from snow_agent.core.exit_cwd import exit_cwd_command
    from snow_agent.entrypoints.agent_tui import chat_app

    _slave, state = typed_terminal
    started, final = tmp_path / "started", tmp_path / "final"
    started.mkdir()
    final.mkdir()
    closed: list[str] = []
    runtime = SimpleNamespace(cwd=started, close_sync=lambda: closed.append("closed"))

    class FakeApp:
        def __init__(self, *, runtime) -> None:
            self.return_code = 3

        def run(self, **kwargs) -> None:
            runtime.cwd = final  # a /project switch moved the chat
            assert state.typed == []

    monkeypatch.setattr(tui, "_terminal_is_interactive", lambda: True)
    monkeypatch.setattr(agent_models, "load_models_config", lambda path: object())
    monkeypatch.setattr(chat_connection, "ChatConnection", lambda spec: runtime)
    monkeypatch.setattr(chat_app, "AgentTuiApp", FakeApp)
    assert tui.launch([]) == 3
    assert _typed(state) == exit_cwd_command(final).encode()
    assert closed == ["closed"]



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

    # Alt+Enter across Kitty, XTerm modifyOtherKeys and legacy Meta+Return
    for seq in ("\x1b[13;3u", "\x1b[27;3;13~", "\x1b\r"):
        evts = parse(seq)
        assert [ev.key for ev in evts] == ["alt+enter"], seq

    # modifyOtherKeys names the unshifted key code last, so printable keys
    # keep their modifier: raising the mode must not turn Alt+B into "b"
    for seq, key in (
        ("\x1b[27;3;98~", "alt+b"),
        ("\x1b[27;5;99~", "ctrl+c"),
        ("\x1b[27;2;9~", "shift+tab"),
    ):
        assert [ev.key for ev in parse(seq)] == [key], seq

    parser = parser_cls()
    assert list(parser.feed("\x1b")) == []
    assert [ev.key for ev in parser.feed("\r\x1b\r")] == ["alt+enter", "alt+enter"]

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


def test_shift_state_only_in_local_apple_terminal(monkeypatch) -> None:
    load = Mock()
    monkeypatch.setattr("ctypes.CDLL", load)
    monkeypatch.setattr(sys, "platform", "darwin")
    for name in ("SSH_TTY", "SSH_CONNECTION", "TMUX", "STY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TERM_PROGRAM", "iTerm.app")
    assert _apple_terminal_shift_reader() is None
    monkeypatch.setenv("TERM_PROGRAM", "Apple_Terminal")
    for name in ("SSH_TTY", "SSH_CONNECTION", "TMUX", "STY"):
        with monkeypatch.context() as patch:
            patch.setenv(name, "active")
            assert _apple_terminal_shift_reader() is None
    load.assert_not_called()

    flags = load.return_value.CGEventSourceFlagsState
    flags.side_effect = [0, 0x10000, 0x20000, 0x30000]
    reader = _apple_terminal_shift_reader()
    assert reader is not None
    assert [reader() for _ in range(4)] == [False, False, True, True]
    load.side_effect = OSError
    assert _apple_terminal_shift_reader() is None


@_posix
def test_inline_driver_eof_exits_promptly_after_ime_burst_and_enter(monkeypatch) -> None:
    """The shared inline input loop: burst-filtered Enter, standalone Enter,
    then a closed pty master ends the loop (no 100% CPU spin)."""
    import termios
    import tty

    shift = Mock(side_effect=[True, False])
    monkeypatch.setattr(
        "snow_agent.entrypoints.agent_tui.terminal._apple_terminal_shift_reader", lambda: shift
    )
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
        # Only standalone CR uses the Mac modifier state. Explicit keyboard
        # protocol events and pasted CR are already unambiguous.
        os.write(master, b"\x1b[13u\x1b[200~a\rb\x1b[201~")
        _wait_for_events(probe, 4)
        assert probe.events[2].key == "enter"
        assert probe.events[3].text == "a\rb"
        shift.assert_not_called()
        os.write(master, b"\r")
        _wait_for_events(probe, 5)
        assert probe.events[-1].key == "shift+enter"
        # Releasing Shift immediately restores plain Enter.
        os.write(master, b"\r")
        _wait_for_events(probe, 6, timeout=5.0)
        assert probe.events[-1].key == "enter"
    finally:
        os.close(master)
    worker.join(timeout=5.0)
    assert not worker.is_alive(), "the inline input loop spun after stdin EOF"
    assert probe.exit_event.is_set()
    assert probe._app.exited.is_set()
    os.close(slave)


@_posix
def test_inline_driver_writes_to_stdout_and_keeps_upstream_sequences() -> None:
    """Inline output shares stdout with the transcript; upstream start/write
    paths keep Kitty flag 1 and no alternate screen while replacing SIGWINCH."""
    assert issubclass(EofAwareLinuxInlineDriver, LinuxInlineDriver)
    assert EofAwareLinuxInlineDriver.__mro__[1] is _ExtendedKeyModes
    assert EofAwareLinuxInlineDriver.__mro__[2] is _DeadTerminalQuiet
    # start_application_mode wraps upstream startup to swap out upstream's
    # bare CSI 2J SIGWINCH handler for the debounced resize handler
    assert (
        EofAwareLinuxInlineDriver.start_application_mode
        is not LinuxInlineDriver.start_application_mode
    )

    async def build() -> EofAwareLinuxInlineDriver:
        # mouse reporting asked for all the same: drags and the wheel belong
        # to the terminal, or selecting text and scrolling stop working
        return EofAwareLinuxInlineDriver(object(), mouse=True)

    driver = asyncio.run(build())
    assert driver._file is sys.__stdout__
    # mouse reporting is never enabled: the wheel keeps scrolling the scrollback
    buffer = io.StringIO()
    driver._file = buffer
    driver._enable_mouse_support()
    driver._disable_mouse_support()
    assert buffer.getvalue() == ""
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


@_posix
def test_drivers_raise_modify_other_keys_with_kitty_and_reset_on_stop(
    monkeypatch,
) -> None:
    """``CSI >4;2m`` rides with the Kitty push and ``CSI >4m`` with its pop.

    tmux drops ``CSI >1u`` as an unknown sequence and only forwards a
    modified Enter as ``CSI 27;<mod>;13~`` once the application raised xterm
    modifyOtherKeys level 2.
    """
    from textual.drivers.linux_driver import LinuxDriver

    monkeypatch.setattr(signal, "signal", lambda *_args: None)

    async def scenario() -> None:
        written: list[str] = []

        def record(self: Any, data: str) -> None:
            written.append(data)

        for cls, upstream, push in (
            (EofAwareLinuxInlineDriver, LinuxInlineDriver, "\x1b[>1u"),
            (EofAwareLinuxDriver, LinuxDriver, "\x1b[>25u"),
        ):
            def fake_start(self: Any, push: str = push) -> None:
                self.write(push)

            def fake_stop(self: Any) -> None:
                self.write("\x1b[<u")

            with monkeypatch.context() as patch:
                patch.setattr(upstream, "write", record)
                patch.setattr(upstream, "start_application_mode", fake_start)
                patch.setattr(upstream, "stop_application_mode", fake_stop)
                driver = cls(object(), mouse=False)
                written.clear()
                driver.start_application_mode()
                assert "".join(written) == "\x1b[>1u\x1b[>4;2m", cls.__name__
                written.clear()
                driver.stop_application_mode()
                assert "".join(written) == "\x1b[<u\x1b[>4m", cls.__name__

                # outside application mode the write path stays untouched
                written.clear()
                driver.write("\x1b[>1u")
                driver.write("\x1b[<u")
                assert "".join(written) == "\x1b[>1u\x1b[<u"

    asyncio.run(scenario())


@_posix
def test_inline_driver_start_application_mode_delegates_and_replaces_sigwinch(
    monkeypatch,
) -> None:
    calls: list[object] = []

    def fake_upstream_start(self: LinuxInlineDriver) -> None:
        calls.append("upstream_start")
        signal.signal(signal.SIGWINCH, lambda *_args: None)

    registered: list[tuple[int, object]] = []
    previous_sigwinch = signal.getsignal(signal.SIGWINCH)

    def fake_signal(signum: int, handler: object) -> object:
        registered.append((signum, handler))
        return previous_sigwinch

    monkeypatch.setattr(LinuxInlineDriver, "start_application_mode", fake_upstream_start)
    monkeypatch.setattr(signal, "signal", fake_signal)

    async def scenario() -> None:
        driver = EofAwareLinuxInlineDriver(object(), mouse=False)
        driver.start_application_mode()
        assert calls == ["upstream_start"]
        assert registered[-1][0] == signal.SIGWINCH
        assert registered[-1][1] == driver._on_sigwinch

    asyncio.run(scenario())


@_posix
def test_inline_driver_sigwinch_debounces_and_queries_cursor_row() -> None:
    class StubApp:
        def __init__(self) -> None:
            self.begins = 0
            self.commits: list[object] = []

        def _begin_terminal_resize(self) -> None:
            self.begins += 1

        def _commit_terminal_resize(self, driver: EofAwareLinuxInlineDriver) -> None:
            self.commits.append(driver)

    async def scenario() -> None:
        app = StubApp()
        driver = EofAwareLinuxInlineDriver(app, mouse=False)

        # Rapid consecutive SIGWINCH bursts coalesce into one synchronous commit callback.
        driver._on_sigwinch(signal.SIGWINCH, None)
        driver._on_sigwinch(signal.SIGWINCH, None)
        driver._on_sigwinch(signal.SIGWINCH, None)
        await asyncio.sleep(0.08)
        assert not app.commits
        driver._on_sigwinch(signal.SIGWINCH, None)
        await asyncio.sleep(_RESIZE_DEBOUNCE_SECONDS + 0.05)
        assert app.begins == 4
        assert app.commits == [driver]

        # Cursor report matches requested column (col 2 -> x=2), ignoring col 0/1.
        buf = io.StringIO()
        driver._file = buf
        task = asyncio.create_task(driver.query_cursor_row(query_col=2, timeout=0.5))
        await asyncio.sleep(0)
        assert "\r\x1b[2C\x1b[6n\r" in buf.getvalue()
        driver._notify_cursor_report((0, 4))
        driver._notify_cursor_report((1, 5))
        await asyncio.sleep(0)
        assert not task.done()
        driver._notify_cursor_report((2, 11))
        assert await task == 11

        # Timeout returns None cleanly without raising.
        assert await driver.query_cursor_row(query_col=2, timeout=0.01) is None

        driver.disable_input()

    asyncio.run(scenario())


def test_inline_resize_math_trims_trailing_spaces_and_avoids_csi_2j() -> None:
    plain_strip = Strip([Segment(" ❯ hi     ")], cell_length=10)
    trimmed, was_trimmed = trim_strip_trailing_spaces(plain_strip)
    assert was_trimmed is True
    assert trimmed.text == " ❯ hi"

    # A filled background is still padding. Leaving it makes every row
    # width-1, and a narrower window wraps the whole page into scrollback.
    bg_strip = Strip(
        [Segment("hi   ", Style(bgcolor="blue"))],
        cell_length=5,
    )
    kept, kept_trimmed = trim_strip_trailing_spaces(bg_strip)
    assert kept_trimmed is True
    assert kept.text == "hi"

    cursor_strip = Strip(
        [Segment("hi"), Segment(" ", Style(reverse=True, bgcolor="blue"))],
        cell_length=3,
    )
    cursor, cursor_trimmed = trim_strip_trailing_spaces(cursor_strip)
    assert cursor_trimmed is False
    assert cursor.text == "hi "

    # CJK double-width wrapping math
    assert wrapped_row_count("中文ab", 4) == 2  # cell width 6 wraps across 2 rows
    assert cursor_sub_row("中文ab", 5, 4) == 1
    assert cursor_sub_row("abc", 3, 4) == 0

    frame = FrameSnapshot(
        lines=("────", " ❯ hello", "────"),
        width=8,
        height=3,
        cursor=Offset(4, 1),
    )
    # At 4 cols line 0 fits one row, line 1 has ' ❯ h' then 'ello' (cursor at cell 4).
    assert rows_above_cursor(frame, 4) == 1
    assert rows_above_cursor(frame, 8) == 1

    # Clear only the reflowed live region. A missing cursor report moves up
    # by rows_above; it does not climb the whole terminal and wipe the banner.
    seq_with_cur = erase_live_region_sequence(
        cur_y=12, rows_above=2, region_rows=4, viewport_rows=20
    )
    assert "\x1b[2J" not in seq_with_cur
    assert "\x1b[H" not in seq_with_cur
    assert seq_with_cur.count("\x1b[2K") == 4
    assert "\x1b[2A" in seq_with_cur
    assert "\n" not in seq_with_cur

    seq_fallback = erase_live_region_sequence(
        cur_y=None, rows_above=1, region_rows=3, viewport_rows=20
    )
    assert "\x1b[2J" not in seq_fallback
    assert "\x1b[H" not in seq_fallback
    assert seq_fallback.count("\x1b[2K") == 3
    assert "\x1b[1A" in seq_fallback
    assert "\n" not in seq_fallback

    # A previous prompt or banner may sit directly above the live page.
    # Neither a narrow window nor proximity to the top authorizes extra erasure.
    for cursor_row in (26, 22, 21):
        measured = erase_live_region_sequence(
            cur_y=cursor_row, rows_above=21, region_rows=26, viewport_rows=32
        )
        assert measured.startswith("\r\x1b[21A\x1b[2K")
        assert measured.count("\x1b[2K") == 26
        assert "\x1b[2J" not in measured and "\x1b[H" not in measured and "\n" not in measured
    overflow = erase_live_region_sequence(
        cur_y=15, rows_above=20, region_rows=23, viewport_rows=16
    )
    assert overflow.startswith("\r\x1b[15A")
    assert overflow.count("\x1b[2K") == 16

    # Reflow can extend past the bottom even when transcript rows sit above
    # the live region. The return motion must land at the same start row.
    clipped = erase_live_region_sequence(
        cur_y=26, rows_above=13, region_rows=18, viewport_rows=28
    )
    assert clipped.startswith("\r\x1b[13A\x1b[2K")
    assert clipped.count("\x1b[2K") == 15
    assert clipped.endswith("\x1b[14A\r")


def test_scrolled_block_prefix_drops_whole_blocks_and_keeps_a_partial() -> None:
    """Rows above the viewport leave the page without taking a block still on screen."""
    blocks = (
        ("", "❯ hello"),
        ("", "▸ thinking"),
        ("", "✓ Write answer.md"),
        ("Here is the summary.",),
    )
    # Five physical rows: the first two blocks and the leading blank of the third.
    whole, omit = scrolled_block_prefix(blocks, 5, 80)
    assert whole == 2
    assert omit == 1
    # The summary block is untouched: omit applies only to the boundary block.
    assert blocks[3] == ("Here is the summary.",)

    # Nothing above the viewport releases nothing.
    assert scrolled_block_prefix(blocks, 0, 80) == (0, 0)
    # A prefix taller than the page releases every block and does not invent an omit.
    assert scrolled_block_prefix(blocks, 20, 80) == (4, 0)


def test_discard_scrolled_does_not_print_and_keeps_the_partial_block() -> None:
    from snow_agent.entrypoints.agent_tui.turn_tail import TurnTail

    printed: list[str] = []
    tail = TurnTail(printed.append, lambda: 10)
    tail._blocks.append(_block("\n❯ hello\n"))
    tail._blocks.append(_block("\n▸ thinking\n"))
    tail._blocks.append(_block("\n✓ Write answer.md\n"))
    tail.discard_scrolled(2, 1)
    assert printed == []
    assert len(tail._blocks) == 1
    assert tail._blocks[0].lines(80) == ["✓ Write answer.md"]


def test_drag_retains_wrap_boundary_and_reconciles_deferred_stream_blocks(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    app = make_app(tmp_path, {first.id: FakeTuiSession(first, [])}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(20, 10)) as pilot:
            await pilot.pause()
            printed: list[str] = []
            tail = app._turn_tail
            tail._printer = printed.append
            tail._budget = lambda: 2
            app._writer.visual_thinking = True
            tail._blocks = [_block("before\n"), _block("测试abcdef\n"), _block("after\n")]
            tail._rebuild(width=20)
            coordinator = app._resize_coordinator
            frame = FrameSnapshot(
                lines=("before", "测试abcdef", "after", "input"),
                width=20, height=4, cursor=Offset(0, 3), block_ends=tail._block_ends,
            )
            coordinator._last_frame = frame
            coordinator.begin_pending()
            tail.emit("new\n")
            assert not printed
            assert len(tail._deferred_overflow) == 2
            tail.restore_overflow()
            # "before" and the first half of "测试abcdef" are already in history.
            # Preserve its continuation at the top of the viewport. Neither of
            # the two blocks evicted during the drag may be printed again.
            retained = coordinator._release_scrolled_page(
                cur_y=2, rows_above=rows_above_cursor(frame, 6), width=6
            )
            assert retained == 1
            tail.handle_terminal_resize(6)
            tail.publish_deferred_overflow()
            assert not printed
            assert [block.lines(6) for block in tail._blocks] == [["after"], ["new"]]

    asyncio.run(scenario())


def _block(chunk: str):
    from snow_agent.entrypoints.agent_tui.turn_tail import _Text

    return _Text(chunk)


def test_inline_update_never_fills_the_last_column() -> None:
    """A full-width row is cropped before the last column and erased with CSI K.

    Occupying the last column marks the row soft-wrapped. Resize then joins it
    with the prompt row, so the old prompt survives the repaint.
    """
    width = 10
    rule = Strip([Segment("─" * width)], cell_length=width)
    update = InlineUpdate([rule, Strip([Segment(" ❯ hi")], cell_length=5)])
    body, lines = render_inline_update(update, Console(width=width), width=width)
    assert body.startswith("\x1b[?7l")
    assert body.endswith("\x1b[?7h\x1b[6n")
    assert lines[0] == "─" * (width - 1)
    assert lines[1] == " ❯ hi"
    assert "\x1b[K" in body
    assert "─" * width not in lines[0]


def test_inline_resize_coordinator_buffers_transcript_and_suppresses_stale_display(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from textual._compositor import InlineUpdate

    async def scenario() -> None:
        first, second = make_entries(tmp_path)
        sessions = {
            first.id: FakeTuiSession(first, [[]]),
            second.id: FakeTuiSession(second, [[]]),
        }
        app = make_app(tmp_path, sessions, first, second)

        class StubDriver:
            is_inline = True
            is_headless = False

            def __init__(self) -> None:
                self.output: list[str] = []

            def _get_terminal_size(self) -> tuple[int, int]:
                return (50, 14)

            async def query_cursor_row(
                self, query_col: int = 2, *, timeout: float = 0.05
            ) -> int:
                return 8

            def write(self, data: str) -> None:
                self.output.append(data)

            def flush(self) -> None:
                pass

            def disable_input(self) -> None:
                pass

        async with app.run_test(size=(40, 12)) as pilot:
            await pilot.pause()
            app_coord = app._resize_coordinator
            driver = StubDriver()
            orig_driver = app._driver
            monkeypatch.setattr(app, "_driver", driver)
            monkeypatch.setattr(
                type(app), "is_headless", property(lambda _self: False)
            )
            try:
                app_coord.begin_pending()
                assert app_coord.pending is True

                # InlineUpdate while resize is pending suppresses stdout rendering.
                update = InlineUpdate(
                    [Strip([Segment(" ❯ hi     ")], cell_length=10)], clear=True
                )
                fallback_calls: list[tuple[Any, Any]] = []
                app_coord.display(
                    app.screen,
                    update,
                    lambda s, r: fallback_calls.append((s, r)),
                )
                assert fallback_calls == []
                assert driver.output == []

                app.write_transcript("queued transcript line\n", refresh=False)
                assert app_coord._pending_transcript == ["queued transcript line\n"]
                await app_coord.commit_resize(driver, app_coord._generation)
                assert app_coord.pending is False
                assert app_coord._pending_transcript == []
                joined = "".join(driver.output)
                assert "queued transcript line" in joined
                assert "\x1b[2J" not in joined
                assert "\x1b[H" not in joined

                # Once no longer pending, display trims trailing spaces and uses CSI K.
                driver.output.clear()
                app_coord.display(
                    app.screen,
                    update,
                    lambda s, r: fallback_calls.append((s, r)),
                )
                rendered = "".join(driver.output)
                assert "\x1b[K" in rendered
                assert " ❯ hi     " not in rendered

                # A resize arriving while a frame is composed must suppress
                # both that frame and its transcript prefix until the retry.
                driver.output.clear()
                old_frame = app_coord._last_frame
                app_coord.enqueue_transcript("one queued row\n")
                with monkeypatch.context() as patch:
                    sizes = iter([(50, 14), (47, 14)])
                    patch.setattr(driver, "_get_terminal_size", lambda: next(sizes))
                    patch.setattr(
                        driver, "_schedule_resize", app_coord.begin_pending, raising=False
                    )
                    app_coord.display(app.screen, update, lambda *_: None)
                assert app_coord.pending and not driver.output
                assert app_coord._last_frame is old_frame
                await app_coord.commit_resize(driver, app_coord._generation)
                assert "".join(driver.output).count("one queued row") == 1
                assert "one queued row" in driver.output[-1]
                assert "\x1b[?7l" in driver.output[-1]

                # A commit superseded before its repaint keeps the frame it
                # erased. Dropping the frame made the next erase a single
                # row, and the repaint scrolled the page into the scrollback
                # once per step of a drag.
                held = FrameSnapshot(
                    lines=("keep-me", "second"),
                    width=40,
                    height=12,
                    cursor=Offset(1, 1),
                )
                app_coord._last_frame = held

                def _superseded(_size: Any, driver: Any = None) -> None:
                    del driver
                    app_coord.begin_pending()

                app_coord.apply_layout = _superseded  # type: ignore[method-assign]
                await app_coord.commit_resize(driver, app_coord._generation)
                kept = app_coord._last_frame
                assert kept is not None and kept is not held
                assert kept.lines == ("", "")
                # The old text would wrap taller at a narrower width and the
                # next erase would climb into the shell line. Blank rows do not.
                assert live_region_rows(kept, 30) == 2
                assert rows_above_cursor(kept, 30) == 0
            finally:
                app._driver = orig_driver

    asyncio.run(scenario())


def test_lines_leaving_the_page_and_the_repaint_are_one_write_parked_at_the_cursor(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Lines that leave the page never reach the terminal on their own.

    The terminal draws the IME composition at its cursor. A write that ends
    with the cursor on the region's top-left - lines printed, repaint still
    to come - made the composition flicker there between the two writes. The
    lines and the repaint that follows them must be one write that starts
    and ends at the parked cursor, with a single flush. A terminal that
    reported synchronized output gets that whole write inside one pair of
    mode 2026 markers; one that did not gets no marker at all.
    """
    from textual import messages

    async def scenario() -> None:
        first, second = make_entries(tmp_path)
        sessions = {
            first.id: FakeTuiSession(first, [[]]),
            second.id: FakeTuiSession(second, [[]]),
        }
        app = make_app(tmp_path, sessions, first, second)

        class StubDriver:
            is_inline = True
            is_headless = False

            def __init__(self) -> None:
                self.output: list[str] = []
                self.flushes = 0

            def _get_terminal_size(self) -> tuple[int, int]:
                return (app.size.width, app.size.height)

            def write(self, data: str) -> None:
                self.output.append(data)

            def flush(self) -> None:
                self.flushes += 1

        def fallback(_screen: Any, _renderable: Any) -> None:
            raise AssertionError("the inline repaint took the non-inline fallback")

        async with app.run_test(size=(40, 12)) as pilot:
            await pilot.pause()
            app_coord = app._resize_coordinator
            driver = StubDriver()
            orig_driver = app._driver
            monkeypatch.setattr(app, "_driver", driver)
            monkeypatch.setattr(
                type(app), "is_headless", property(lambda _self: False)
            )
            try:
                assert app._sync_available is False

                app.write_transcript("❯ first line\n")
                assert len(driver.output) == 1, (
                    "the lines and the repaint reached the terminal as separate writes:\n"
                    f"{[write[:60] for write in driver.output]}"
                )
                (first_write,) = driver.output
                assert driver.flushes == 1
                parked = app._previous_cursor_position
                assert parked.y > 0, "the cursor did not park on a row below the page"
                assert first_write.endswith("\x1b[6n" + Control_move(parked))

                driver.output.clear()
                driver.flushes = 0
                app.write_transcript("❯ second line\n")
                (second_write,) = driver.output
                assert driver.flushes == 1, "the lines and the repaint were not flushed together"
                assert second_write.startswith(
                    Control_move(-parked) + "\x1b[0m\r❯ second line\x1b[K\n"
                )
                assert second_write.endswith("\x1b[6n" + Control_move(parked))
                assert app._previous_cursor_position == parked
                for marker in ("\x1b[?2026h", "\x1b[?2026l"):
                    assert marker not in first_write + second_write

                # The terminal's report is accepted for the inline driver too.
                app._on_terminal_supports_synchronized_output(
                    messages.TerminalSupportsSynchronizedOutput()
                )
                assert app._sync_available is True
                driver.output.clear()
                driver.flushes = 0
                app.write_transcript("❯ third line\n")
                (third_write,) = driver.output
                assert driver.flushes == 1
                assert third_write.startswith(
                    "\x1b[?2026h" + Control_move(-parked) + "\x1b[0m\r❯ third line\x1b[K\n"
                )
                assert third_write.endswith("\x1b[6n" + Control_move(parked) + "\x1b[?2026l")
                assert third_write.count("\x1b[?2026h") == 1
                assert third_write.count("\x1b[?2026l") == 1

                # A repaint without lines is one synchronized update as well.
                driver.output.clear()
                driver.flushes = 0
                update = InlineUpdate([Strip([Segment(" ❯ hi     ")], cell_length=10)])
                app_coord.display(app.screen, update, fallback)
                (frame,) = driver.output
                assert driver.flushes == 1
                assert frame.startswith("\x1b[?2026h")
                assert frame.endswith("\x1b[6n" + Control_move(parked) + "\x1b[?2026l")
                assert frame.count("\x1b[?2026h") == 1 and frame.count("\x1b[?2026l") == 1
            finally:
                app._driver = orig_driver

    asyncio.run(scenario())
