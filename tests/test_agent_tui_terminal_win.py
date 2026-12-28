"""Exercise Win32 record handling without requiring an interactive desktop."""

import asyncio
import io
from unittest.mock import Mock, call

import pytest

from snow_agent.core.errors import SnowError
from snow_agent.entrypoints.agent_tui import terminal_win as win


def _records(text):
    raw = text.encode("utf-16-le")
    return [
        win._Record(1, win._Key(1, 1, 0, 0, int.from_bytes(raw[i : i + 2], "little"), 32))
        for i in range(0, len(raw), 2)
    ]


def test_console_modes_restore_after_failure(monkeypatch):
    console = object.__new__(win._Console)
    console.input, console.output = 11, 12
    console.api = Mock()
    console._mode = Mock(side_effect=[7, 2])
    console.api.GetConsoleCP.return_value = 936
    console.api.GetConsoleOutputCP.return_value = 437
    console.api.SetConsoleMode.side_effect = [False, True, True]
    monkeypatch.setattr(win, "_Console", lambda: console)
    with pytest.raises(SnowError) as error:
        win.check_terminal()
    assert error.value.code == "terminal_unsupported"
    assert console.api.SetConsoleMode.call_args_list == [
        call(12, 7),
        call(11, 7),
        call(12, 2),
    ]
    console.api.SetConsoleCP.assert_called_with(936)
    console.api.SetConsoleOutputCP.assert_called_with(437)
    assert console.before is None


def test_console_modes_restore_after_input_mode_failure(monkeypatch):
    console = object.__new__(win._Console)
    console.input, console.output = 11, 12
    console.api = Mock()
    console._mode = Mock(side_effect=[7, 2])
    console.api.GetConsoleCP.return_value = 936
    console.api.GetConsoleOutputCP.return_value = 437
    console.api.SetConsoleMode.side_effect = [True, False, True, True]
    monkeypatch.setattr(win, "_Console", lambda: console)
    with pytest.raises(SnowError) as error:
        win.check_terminal()
    assert error.value.code == "terminal_unsupported"
    assert console.api.SetConsoleMode.call_args_list == [
        call(12, 7),
        call(11, 0x288),
        call(11, 7),
        call(12, 2),
    ]
    console.api.SetConsoleCP.assert_called_with(936)
    console.api.SetConsoleOutputCP.assert_called_with(437)
    assert console.before is None


def test_start_application_mode_failure_cleans_up(monkeypatch):
    async def run():
        console = Mock()
        console.viewport.return_value = (80, 24)
        monkeypatch.setattr(win, "_enable_console", lambda: console)
        driver = win.EofAwareWindowsInlineDriver(Mock())
        driver._file = io.StringIO()
        driver._send_size = Mock(side_effect=RuntimeError("boom"))
        with pytest.raises(RuntimeError, match="boom"):
            driver.start_application_mode()
        console.restore.assert_called_once()
        assert driver._console is None

    asyncio.run(run())


def test_write_and_flush_oserror_exit_on_input_end():
    async def run():
        for method_name in ("write", "flush"):
            driver = win.EofAwareWindowsInlineDriver(Mock())
            driver.exit_on_input_end = Mock()
            driver._file = Mock()
            getattr(driver._file, method_name).side_effect = OSError("broken pipe")
            if method_name == "write":
                driver.write("hello")
            else:
                driver.flush()
            driver.exit_on_input_end.assert_called_once()

    asyncio.run(run())


def test_stop_application_mode_is_noop_when_console_is_none():
    async def run():
        driver = win.EofAwareWindowsInlineDriver(Mock())
        driver._file = Mock()
        driver.stop_application_mode()
        driver._file.write.assert_not_called()
        driver._file.flush.assert_not_called()

    asyncio.run(run())


def test_inline_console_sequences_and_viewport(monkeypatch):
    async def run():
        info = win._BufferInfo(size=(80, 9001), left=1, right=80, top=40, bottom=64)
        assert info.viewport == (80, 25)
        console = Mock()
        console.viewport.return_value = info.viewport
        monkeypatch.setattr(win, "_enable_console", lambda: console)
        driver = win.EofAwareWindowsInlineDriver(Mock())
        driver._file = io.StringIO()
        driver.send_message = Mock()
        driver.run_input_thread = Mock()
        driver.start_application_mode()
        driver.stop_application_mode()
        written = driver._file.getvalue()
        assert "1049" not in written and not driver._mouse
        assert "\x1b[?2026$p" in written
        assert "\x1b[?2004h" in written and "\x1b[?2004l" in written
        console.restore.assert_called_once()

    asyncio.run(run())


def test_input_ime_surrogates_modifiers_cursor_resize_and_eof():
    async def run():
        app = Mock()
        driver = win.EofAwareWindowsInlineDriver(app)
        driver._viewport = (80, 24)
        console = driver._console = Mock()
        console.viewport.return_value = (90, 25)
        resize = win._Record(4)
        console.read.side_effect = [
            _records("中文\r"),
            _records("🌨")[:1],
            _records("🌨")[1:],
            _records("\x1b[13;2u\x1b[27;2;13~\x1b[Z"),
            [win._Record(1, win._Key(1, 1, code, 0, code, 16)) for code in (13, 9)],
            _records("\x1b[12;4R"),
            [resize],
            [resize],
            EOFError(),
        ]
        keys = []
        driver.process_message = lambda event: keys.append(
            event.character if event.character and event.character.isprintable() else event.key
        )
        driver._schedule_resize = Mock()
        driver._file = io.StringIO()
        waiter = asyncio.create_task(driver.query_cursor_row(3))
        await asyncio.sleep(0)
        driver.run_input_thread()
        assert await waiter == 11
        assert keys == [
            "中",
            "文",
            "🌨",
            "shift+enter",
            "shift+enter",
            "shift+tab",
            "shift+enter",
            "shift+tab",
        ]
        driver._schedule_resize.assert_called_once()
        app.exit.assert_called_once()
        assert driver._terminal_dead and driver.cursor_origin == (3, 11)

    asyncio.run(run())


def test_console_wait_failure_and_empty_read_end_input():
    console = object.__new__(win._Console)
    console.input = 42
    console.api = Mock()
    console.api.WaitForMultipleObjects.side_effect = [258, -1, 0, 0]
    console.api.ReadConsoleInputW.side_effect = [False, True]
    assert console.read() == []
    for _ in range(3):
        with pytest.raises(EOFError):
            console.read()
    assert console.api.ReadConsoleInputW.call_count == 2


def test_resize_burst_commits_latest_viewport_once():
    async def run():
        app = Mock()
        driver = win.EofAwareWindowsInlineDriver(app)
        committed = asyncio.Event()
        app._commit_terminal_resize.side_effect = lambda _: committed.set()
        driver._schedule_resize()
        previous = driver._resize_handle
        driver._schedule_resize()
        assert previous.cancelled()
        await asyncio.wait_for(committed.wait(), timeout=1)
        app._commit_terminal_resize.assert_called_once_with(driver)
        driver._schedule_resize()
        driver.disable_input()
        assert driver._resize_handle is None

    asyncio.run(run())
