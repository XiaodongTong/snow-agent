"""Unit tests for the built-in agent Bash tool.

Covers exit codes and stream capture, workspace cwd, closed stdin,
inherited environment, bash execution, timeout termination of the whole
process group, the nothing-outlives-the-call invariant for background
children and setsid escapees, signal-kill note semantics, head-and-tail
truncation for ASCII / CJK / dual-flood output, interrupt (running, during
startup and idle), and the metadata-only logging contract. All process
tests use 1-2 second timeouts and pid-file signals, never long sleeps.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import signal
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from snow_agent.core import agent_shell
from snow_agent.core.agent_shell import (
    _BUDGET_MARK,
    MAX_BASH_ENVELOPE_BYTES,
    MAX_BASH_HEAD_BYTES,
    MAX_BASH_TAIL_BYTES,
    MAX_BASH_TIMEOUT_SECONDS,
    MIN_BASH_TIMEOUT_SECONDS,
    BashTool,
    _StreamBuffer,
)
from snow_agent.core.agent_tools import WorkspaceTools

#: The agent loop replaces oversized tool results wholesale above this bound.
LOOP_TOOL_RESULT_LIMIT = 64 * 1024


def make_tools(root: Path) -> WorkspaceTools:
    """Tools bound to the resolved workspace root (tmp paths are /private/...)."""
    return WorkspaceTools(root.resolve())


def ok(result: dict[str, Any]) -> dict[str, Any]:
    assert result["ok"] is True, result
    return result["data"]


def _wait_for_file(path: Path, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return
        time.sleep(0.02)
    pytest.fail(f"{path} never appeared")


def _assert_pid_gone(pid: int, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except OSError:
            return
        time.sleep(0.05)
    pytest.fail(f"pid {pid} is still alive")


@pytest.fixture()
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    root.mkdir()
    return root


# ---- result envelope -----------------------------------------------------------------


def test_bash_exit_codes_and_streams(workspace: Path) -> None:
    tools = make_tools(workspace)
    data = ok(tools.execute("Bash", {"command": "echo out; echo err 1>&2; exit 3"}))
    assert data == {
        "exit_code": 3,
        "stdout": "out\n",
        "stderr": "err\n",
        "timed_out": False,
        "truncated": False,
    }
    assert "note" not in data
    assert ok(tools.execute("Bash", {"command": "true"}))["exit_code"] == 0


def test_bash_cwd_is_workspace_root(workspace: Path) -> None:
    tools = make_tools(workspace)
    data = ok(tools.execute("Bash", {"command": "pwd -P"}))
    assert data["stdout"].strip() == str(tools.root)


def test_bash_stdin_is_closed(workspace: Path) -> None:
    tools = make_tools(workspace)
    # cat would block until the timeout if stdin were not DEVNULL
    data = ok(tools.execute("Bash", {"command": "cat", "timeout": 5}))
    assert data["exit_code"] == 0 and data["stdout"] == ""


def test_bash_environment_inherited(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SNOW_AGENT_TOOL_TEST_VAR", "inherited-value")
    tools = make_tools(workspace)
    data = ok(tools.execute("Bash", {"command": 'printf "%s" "$SNOW_AGENT_TOOL_TEST_VAR"'}))
    assert data["stdout"] == "inherited-value"


def test_bash_runs_under_bash(workspace: Path) -> None:
    tools = make_tools(workspace)
    data = ok(tools.execute("Bash", {"command": 'printf "%s" "$BASH_VERSION"'}))
    assert data["stdout"] != ""  # empty would mean the sh fallback


def test_bash_timeout_boundary_values(workspace: Path) -> None:
    tools = make_tools(workspace)
    assert ok(
        tools.execute("Bash", {"command": "true", "timeout": MAX_BASH_TIMEOUT_SECONDS})
    )["exit_code"] == 0
    assert ok(
        tools.execute("Bash", {"command": "true", "timeout": MIN_BASH_TIMEOUT_SECONDS})
    )["exit_code"] == 0


# ---- timeout and signals ---------------------------------------------------------------


def test_bash_timeout_kills_process_group(workspace: Path) -> None:
    tools = make_tools(workspace)
    result = tools.execute(
        "Bash", {"command": "sleep 30 & echo $! > child.pid; wait", "timeout": 1}
    )
    assert result["ok"] is True
    data = result["data"]
    assert data["timed_out"] is True
    assert data["exit_code"] < 0
    assert "timeout" in data["note"]
    _assert_pid_gone(int((workspace / "child.pid").read_text()))


def test_bash_signal_exit_explained_in_note(workspace: Path) -> None:
    tools = make_tools(workspace)
    data = ok(tools.execute("Bash", {"command": "kill -TERM $$", "timeout": 10}))
    assert data["timed_out"] is False
    assert data["exit_code"] == -15
    assert "signal" in data["note"]


# ---- output budgets ----------------------------------------------------------------


def test_bash_large_ascii_output_keeps_head_and_tail(workspace: Path) -> None:
    tools = make_tools(workspace)
    command = "yes 'x-line' | head -c 300000; printf 'THE-END'"
    result = tools.execute("Bash", {"command": command, "timeout": 30})
    data = ok(result)
    assert data["truncated"] is True
    assert "note" in data
    assert "bytes of output skipped" in data["stdout"]  # middle marked inline
    assert "x-line" in data["stdout"]  # the head survives
    assert "THE-END" in data["stdout"]  # the true tail survives (failure info)
    assert data["stdout"].endswith("THE-END")
    serialized = len(json.dumps(result).encode("utf-8"))
    assert serialized <= MAX_BASH_ENVELOPE_BYTES
    assert serialized <= LOOP_TOOL_RESULT_LIMIT  # never re-truncated by the loop


def test_bash_large_cjk_output_stays_within_loop_budget(workspace: Path) -> None:
    tools = make_tools(workspace)
    # 30000 CJK chars: 90 KB raw fits the stream buffer, ~180 KB serialized
    # (6 bytes/char escaped), so only the envelope budget clips it.
    result = tools.execute("Bash", {"command": 'printf "雪%.0s" {1..30000}', "timeout": 30})
    data = ok(result)
    assert data["truncated"] is True
    assert _BUDGET_MARK in data["stdout"]
    assert len(data["stdout"]) > 0
    serialized = len(json.dumps(result).encode("utf-8"))
    assert serialized <= MAX_BASH_ENVELOPE_BYTES
    assert serialized <= LOOP_TOOL_RESULT_LIMIT  # never re-truncated by the loop


def test_bash_both_streams_flood_without_deadlock(workspace: Path) -> None:
    tools = make_tools(workspace)
    command = "yes 'out-line' | head -c 300000 & yes 'err-line' | head -c 300000 >&2; wait"
    result = tools.execute("Bash", {"command": command, "timeout": 20})
    data = ok(result)
    assert data["exit_code"] == 0
    assert data["timed_out"] is False
    assert data["truncated"] is True
    assert "bytes of output skipped" in data["stdout"]
    assert "bytes of output skipped" in data["stderr"]
    assert "out-line" in data["stdout"]
    assert "err-line" in data["stderr"]
    assert len(json.dumps(result).encode("utf-8")) <= LOOP_TOOL_RESULT_LIMIT


# ---- head/tail junction decoding -----------------------------------------------------


def test_stream_buffer_junction_multibyte_char_stays_whole() -> None:
    """With nothing dropped between head and tail, the segments decode as one
    block: a CJK character straddling the 64 KiB junction falls whole into
    the tail instead of becoming two replacement markers."""
    buffer = _StreamBuffer(MAX_BASH_HEAD_BYTES, MAX_BASH_TAIL_BYTES)
    payload = b"x" * (MAX_BASH_HEAD_BYTES - 1) + "雪".encode() + b"y" * 40
    buffer.append(payload)
    assert buffer.dropped == 0  # the stream itself truncated nothing
    head, tail = buffer.segments()
    assert "\ufffd" not in head
    assert "\ufffd" not in tail
    assert head == "x" * (MAX_BASH_HEAD_BYTES - 1)
    assert tail == "雪" + "y" * 40


def test_bash_stream_junction_multibyte_output_not_truncated(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end: 65 KiB output whose multi-byte character spans the 65536
    offset survives decode with no U+FFFD and ``truncated`` false.

    The result-envelope budget is lifted for this test (any single stream
    past 64 KiB exceeds the real 60 KiB budget, which is a separate,
    already-covered truncation path) so the assertion isolates the stream
    buffer's junction handling.
    """
    monkeypatch.setattr(agent_shell, "MAX_BASH_ENVELOPE_BYTES", 16 * 1024 * 1024)
    tools = make_tools(workspace)
    command = "python3 -c \"import sys; sys.stdout.write('x' * 65535 + '雪' + 'y' * 40)\""
    data = ok(tools.execute("Bash", {"command": command, "timeout": 30}))
    assert data["truncated"] is False
    assert data["timed_out"] is False
    assert "\ufffd" not in data["stdout"]
    assert data["stdout"] == "x" * 65535 + "雪" + "y" * 40


# ---- stream fd ownership ---------------------------------------------------------------


def test_bash_reader_fds_are_dup_copies_and_wrappers_close_once(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reader threads drain through ``os.dup`` copies of the raw fds; the
    Popen io wrappers keep the originals and the worker closes them exactly
    once when the call ends."""
    captured: dict[str, Any] = {}
    real_popen = agent_shell.subprocess.Popen

    def recording_popen(*args: Any, **kwargs: Any) -> Any:
        proc = real_popen(*args, **kwargs)
        captured["proc"] = proc
        return proc

    monkeypatch.setattr(agent_shell.subprocess, "Popen", recording_popen)
    tools = make_tools(workspace)
    data = ok(
        tools.execute(
            "Bash",
            {"command": "echo through-dup; echo err 1>&2", "timeout": 10},
        )
    )
    assert data["stdout"] == "through-dup\n"  # both drains saw EOF via their copies
    assert data["stderr"] == "err\n"
    proc = captured["proc"]
    assert proc.stdout is not None and proc.stderr is not None
    assert proc.stdout.closed
    assert proc.stderr.closed


def test_bash_dup_failure_fails_io_error_and_cleans_up(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing ``os.dup`` aborts the call with ``io_error``, kills the
    already-spawned command and closes the wrappers - nothing leaks."""
    captured: dict[str, Any] = {}
    real_popen = agent_shell.subprocess.Popen

    def recording_popen(*args: Any, **kwargs: Any) -> Any:
        proc = real_popen(*args, **kwargs)
        captured["proc"] = proc
        return proc

    monkeypatch.setattr(agent_shell.subprocess, "Popen", recording_popen)

    def failing_dup(fd: int) -> int:
        raise OSError("descriptor exhaustion simulated")

    monkeypatch.setattr(agent_shell.os, "dup", failing_dup)
    tools = make_tools(workspace)
    result = tools.execute("Bash", {"command": "sleep 20", "timeout": 10})
    assert result["ok"] is False
    assert result["error"]["code"] == "io_error"
    proc = captured["proc"]
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and proc.poll() is None:
        time.sleep(0.05)
    assert proc.poll() is not None  # the spawned command was terminated
    assert proc.stdout is not None and proc.stderr is not None
    assert proc.stdout.closed
    assert proc.stderr.closed


# ---- nothing outlives the call -------------------------------------------------------


def test_bash_background_child_does_not_outlive_call(workspace: Path) -> None:
    tools = make_tools(workspace)
    started = time.monotonic()
    result = tools.execute(
        "Bash", {"command": "sleep 30 & echo $! > child.pid; echo started", "timeout": 10}
    )
    elapsed = time.monotonic() - started
    data = ok(result)
    assert data == {
        "exit_code": 0,
        "stdout": "started\n",
        "stderr": "",
        "timed_out": False,
        "truncated": False,
    }
    assert elapsed < 3.0  # must not wait for the background child
    _assert_pid_gone(int((workspace / "child.pid").read_text()))


def test_bash_setsid_escapee_holding_pipe_returns_bounded(workspace: Path) -> None:
    """A setsid-escaped process holding the pipe cannot be killed, but the
    call still returns bounded instead of blocking on its pipes."""
    tools = make_tools(workspace)
    escapee = (
        'python3 -c "import os, signal, time;'
        " signal.signal(signal.SIGTERM, signal.SIG_IGN); os.setsid();"
        ' time.sleep(20)"'
    )
    command = f"{escapee} & echo $! > child.pid; echo started"
    started = time.monotonic()
    result = tools.execute("Bash", {"command": command, "timeout": 10})
    elapsed = time.monotonic() - started
    data = ok(result)
    assert data["exit_code"] == 0
    assert "started" in data["stdout"]
    assert data["timed_out"] is False
    assert elapsed < 3.0
    pid = int((workspace / "child.pid").read_text())
    with contextlib.suppress(ProcessLookupError):  # cleanup the survivor
        os.kill(pid, signal.SIGKILL)
    _assert_pid_gone(pid)


def test_bash_non_utf8_output_is_replaced_not_fatal(workspace: Path) -> None:
    tools = make_tools(workspace)
    data = ok(tools.execute("Bash", {"command": "printf '\\xff\\xfe'; exit 1"}))
    assert data["exit_code"] == 1
    assert data["stdout"] == "\ufffd\ufffd"
    assert data["truncated"] is False


# ---- interruption --------------------------------------------------------------------


def test_bash_interrupt_stops_command_and_children(workspace: Path) -> None:
    tools = make_tools(workspace)
    command = "echo $$ > self.pid; sleep 30 & echo $! > child.pid; wait"
    outcome: dict[str, Any] = {}

    def run() -> None:
        outcome["result"] = tools.execute("Bash", {"command": command, "timeout": 30})

    worker = threading.Thread(target=run)
    worker.start()
    _wait_for_file(workspace / "self.pid")
    tools.interrupt()
    worker.join(timeout=5)
    assert not worker.is_alive()
    data = ok(outcome["result"])
    assert data["timed_out"] is False
    assert data["exit_code"] < 0
    _assert_pid_gone(int((workspace / "self.pid").read_text()))
    _assert_pid_gone(int((workspace / "child.pid").read_text()))


def test_bash_interrupt_during_startup_still_kills(workspace: Path) -> None:
    """An interrupt that arrives while the command is starting is not lost."""
    tool = BashTool(workspace.resolve())
    with tool._lock:
        tool._starting = True  # execute entered, process not registered yet
    tool.interrupt()  # must be remembered, not dropped as an idle no-op
    outcome: dict[str, Any] = {}

    def run() -> None:
        outcome["result"] = tool.execute({"command": "sleep 5", "timeout": 10})

    worker = threading.Thread(target=run)
    worker.start()
    worker.join(timeout=4)
    assert not worker.is_alive()
    data = ok(outcome["result"])
    assert data["timed_out"] is False
    assert data["exit_code"] < 0


def test_bash_interrupt_idle_is_harmless(workspace: Path) -> None:
    tools = make_tools(workspace)
    tools.interrupt()  # must not poison the next command
    data = ok(tools.execute("Bash", {"command": "echo still-works", "timeout": 5}))
    assert data["stdout"] == "still-works\n"


# ---- logging ---------------------------------------------------------------------------


def test_bash_logging_records_metadata_only(
    workspace: Path, caplog: pytest.LogCaptureFixture
) -> None:
    tools = make_tools(workspace)
    logger = logging.getLogger("snow_agent")
    logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.INFO, logger="snow_agent"):
            ok(tools.execute("Bash", {"command": "echo super-secret-command"}))
    finally:
        logger.removeHandler(caplog.handler)
    payloads = [record.getMessage() for record in caplog.records if record.name == "snow_agent"]
    assert any('"tool": "Bash"' in p and '"ok": true' in p for p in payloads)
    joined = " ".join(payloads)
    assert "super-secret-command" not in joined
    assert "command" not in joined
