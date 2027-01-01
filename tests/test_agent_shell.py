"""Unit tests for the built-in agent Bash tool.

Covers exit codes and stream capture, workspace cwd, closed stdin,
inherited environment, bash execution, a working directory of the call's
own, the ``background`` switch, a timeout sent in milliseconds, timeout
termination of the whole process group, the nothing-outlives-the-call invariant for background
children and setsid escapees, signal-kill note semantics, head-and-tail
truncation for ASCII / CJK / dual-flood output, interrupt (running, during
startup and idle), and the metadata-only logging contract. All process
tests use 1-2 second timeouts and pid-file signals, never long sleeps.
"""

from __future__ import annotations

import contextlib
import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from _platform_checks import powershell_child, probe_pid
from _platform_checks import shell_command as _command
from snow_agent.core import agent_shell
from snow_agent.core.agent_shell import (
    _BUDGET_MARK,
    BASH_SCHEMA,
    DEFAULT_BASH_TIMEOUT_SECONDS,
    MAX_BASH_ENVELOPE_BYTES,
    MAX_BASH_HARD_TIMEOUT_SECONDS,
    MAX_BASH_HEAD_BYTES,
    MAX_BASH_TAIL_BYTES,
    MAX_BASH_TIMEOUT_SECONDS,
    MIN_BASH_TIMEOUT_SECONDS,
    BashTool,
    RunBashLimits,
    _fit_envelope,
    _halve_head,
    _StreamBuffer,
    _StreamText,
)
from snow_agent.core.agent_tool_results import result_json, serialized_bytes
from snow_agent.core.agent_tool_text import tool_result_text
from snow_agent.core.agent_tools import WorkspaceTools

#: The agent loop replaces oversized tool results wholesale above this bound.
LOOP_TOOL_RESULT_LIMIT = 64 * 1024


WINDOWS = os.name == "nt"
_PS_CHILD = powershell_child("child.pid", "self.pid")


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
            probe_pid(pid)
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


def test_bash_accepts_multiline_script_near_command_limit(workspace: Path) -> None:
    command = "# " + "x" * 14_000 + "\necho complete"
    data = ok(make_tools(workspace).execute("Bash", {"command": command}))
    assert data["exit_code"] == 0 and data["stdout"].strip() == "complete"


def test_bash_exit_codes_and_streams(workspace: Path) -> None:
    tools = make_tools(workspace)
    data = ok(
        tools.execute(
            "Bash",
            {
                "command": _command(
                    "echo out; echo err 1>&2; exit 3",
                    "echo out; [Console]::Error.WriteLine('err'); exit 3",
                )
            },
        )
    )
    assert data == {
        "exit_code": 3,
        "stdout": "out\n",
        "stderr": "err\n",
        "timed_out": False,
        "truncated": False,
    }
    assert "note" not in data
    assert ok(tools.execute("Bash", {"command": _command("true", "exit 0")}))["exit_code"] == 0


@pytest.mark.skipif(sys.platform != "linux", reason="Linux OOM scoring")
def test_bash_oom_priority_is_inherited_only_by_tool_processes(workspace: Path) -> None:
    score = Path("/proc/self/oom_score_adj")
    if not os.access(score, os.W_OK):
        pytest.skip("oom_score_adj is unavailable")
    original = score.read_text()
    # Keep the shell alive so cat reads a distinct child's score.
    command = "cat /proc/$$/oom_score_adj; cat /proc/self/oom_score_adj; exit 0"
    data = ok(BashTool(workspace).execute({"command": command}))
    assert score.read_text() == original
    assert data == {
        "exit_code": 0,
        "stdout": "1000\n1000\n",
        "stderr": "",
        "timed_out": False,
        "truncated": False,
    }


def test_bash_cwd_is_workspace_root(workspace: Path) -> None:
    tools = make_tools(workspace)
    data = ok(tools.execute("Bash", {"command": _command("pwd -P", "(Get-Location).Path")}))
    assert data["stdout"].strip() == str(tools.root)


def test_bash_stdin_is_closed(workspace: Path) -> None:
    tools = make_tools(workspace)
    # cat would block until the timeout if stdin were not DEVNULL
    data = ok(
        tools.execute(
            "Bash",
            {
                "command": _command("cat", "[Console]::Write([Console]::In.ReadToEnd())"),
                "timeout": 5,
            },
        )
    )
    assert data["exit_code"] == 0 and data["stdout"] == ""


def test_bash_environment_inherited(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SNOW_AGENT_TOOL_TEST_VAR", "inherited-value")
    tools = make_tools(workspace)
    data = ok(
        tools.execute(
            "Bash",
            {
                "command": _command(
                    'printf "%s" "$SNOW_AGENT_TOOL_TEST_VAR"',
                    "[Console]::Write($env:SNOW_AGENT_TOOL_TEST_VAR)",
                )
            },
        )
    )
    assert data["stdout"] == "inherited-value"


def test_bash_runs_under_bash(workspace: Path) -> None:
    tools = make_tools(workspace)
    data = ok(
        tools.execute(
            "Bash",
            {
                "command": _command(
                    'printf "%s" "$BASH_VERSION"', "$PSVersionTable.PSVersion.ToString()"
                )
            },
        )
    )
    assert data["stdout"] != ""  # empty would mean the sh fallback


def test_bash_timeout_boundary_values(workspace: Path) -> None:
    tools = make_tools(workspace)
    assert (
        ok(
            tools.execute(
                "Bash", {"command": _command("true", "exit 0"), "timeout": MAX_BASH_TIMEOUT_SECONDS}
            )
        )["exit_code"]
        == 0
    )
    assert (
        ok(
            tools.execute(
                "Bash", {"command": _command("true", "exit 0"), "timeout": MIN_BASH_TIMEOUT_SECONDS}
            )
        )["exit_code"]
        == 0
    )


# ---- timeout, background handoff and signals -------------------------------------------


def test_bash_defaults_and_schema_teach_background_handoff() -> None:
    assert DEFAULT_BASH_TIMEOUT_SECONDS == 30
    assert MAX_BASH_HARD_TIMEOUT_SECONDS == 24 * 3600
    desc = BASH_SCHEMA["description"].lower()
    assert "background" in desc
    assert "notifies" in desc or "notify" in desc
    assert "poll" in desc
    assert "24-hour" in desc or "24 hour" in desc
    for schema in (BASH_SCHEMA, RunBashLimits.from_env().schema()):
        help_text = schema["description"]
        if WINDOWS:
            assert "PowerShell" in help_text and "entire process tree" in help_text
            continue
        assert "process group" in help_text and "terminated" in help_text
        assert "nohup" in help_text and "setsid" in help_text
        assert "background: true" in help_text and "no trailing &" in help_text


def test_bash_exceeding_foreground_wait_hands_off_to_background(workspace: Path) -> None:
    """In WorkspaceTools, exceeding ``timeout`` hands the command off to background
    without killing it, returns partial output, and delivers the final result on exit."""
    tools = make_tools(workspace)
    try:
        result = tools.execute(
            "Bash",
            {
                "command": _command(
                    "echo before-handoff; sleep 1.6; echo after-handoff",
                    "echo before-handoff; Start-Sleep -Milliseconds 1600; echo after-handoff",
                ),
                "timeout": 1,
            },
        )
        data = ok(result)
        assert data["backgrounded"] is True
        assert data["status"] == "running"
        assert data["command_id"] == "bg-1"
        assert "before-handoff" in data["stdout"]
        assert "after-handoff" not in data["stdout"]
        assert "exit_code" not in data
        assert "background" in data["note"].lower()
        assert tools.background.running_count == 1

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not tools.background.has_pending_deliveries:
            time.sleep(0.05)
        assert tools.background.has_pending_deliveries
        notif = tools.background.pop_next_delivery()
        assert notif is not None
        assert notif.command_id == "bg-1"
        assert notif.exit_code == 0
        assert notif.timed_out is False
        assert "before-handoff" in notif.stdout
        assert "after-handoff" in notif.stdout
        assert tools.background.running_count == 0
    finally:
        tools.close()


def test_bash_workdir_sets_the_working_directory(workspace: Path) -> None:
    (workspace / "sub").mkdir()
    (workspace / "sub" / "plain.txt").write_text("x", encoding="utf-8")
    tools = make_tools(workspace)
    sub = str((workspace / "sub").resolve())
    # workspace-relative and absolute alike; the default stays the workspace
    data = ok(
        tools.execute(
            "Bash", {"command": _command("pwd -P", "(Get-Location).Path"), "workdir": "sub"}
        )
    )
    assert data["stdout"].strip() == sub
    assert (
        ok(
            tools.execute(
                "Bash", {"command": _command("pwd -P", "(Get-Location).Path"), "workdir": sub}
            )
        )["stdout"].strip()
        == sub
    )
    assert ok(tools.execute("Bash", {"command": _command("pwd -P", "(Get-Location).Path")}))[
        "stdout"
    ].strip() == str(tools.root)
    # a working directory that is missing or not a directory fails before anything runs
    result = tools.execute("Bash", {"command": "pwd > ran.txt", "workdir": "missing"})
    assert result["error"]["code"] == "not_found"
    assert "missing" in result["error"]["message"]
    result = tools.execute("Bash", {"command": "pwd", "workdir": "sub/plain.txt"})
    assert result["error"]["code"] == "not_a_directory"
    result = tools.execute("Bash", {"command": "pwd", "workdir": "sub/plain.txt/deeper"})
    assert result["error"]["code"] == "not_a_directory"
    assert not (workspace / "ran.txt").exists()


def test_bash_background_switch_hands_off_at_once(workspace: Path) -> None:
    """``background: true`` does not wait for ``timeout``; the final result is
    delivered when the command ends."""
    tools = make_tools(workspace)
    try:
        started = time.monotonic()
        data = ok(tools.execute("Bash", {"command": "sleep 3; echo done", "background": True}))
        assert time.monotonic() - started < 2.5
        assert data["backgrounded"] is True and data["status"] == "running"
        assert tools.background.running_count == 1
    finally:
        tools.close()
    assert tools.background.running_count == 0


def test_bash_background_switch_reports_a_command_that_ends_at_once(workspace: Path) -> None:
    """A command that finishes inside the hand-off second returns its own result."""
    tools = make_tools(workspace)
    try:
        data = ok(tools.execute("Bash", {"command": "echo quick; exit 7", "background": True}))
        assert "backgrounded" not in data
        assert data["exit_code"] == 7 and data["stdout"] == "quick\n"
        assert tools.background.running_count == 0
    finally:
        tools.close()


def test_bash_timeout_given_in_milliseconds(workspace: Path) -> None:
    """Other agents name the same parameter in milliseconds: such a value is
    read in that unit and the result says so."""
    tools = make_tools(workspace)
    try:
        over = MAX_BASH_TIMEOUT_SECONDS + 1
        result = tools.execute("Bash", {"command": "echo hi", "timeout": over})
        assert ok(result)["stdout"] == "hi\n"
        assert f"{over} seconds" in result["note"] and "capped at 600 seconds" in result["note"]
        result = tools.execute("Bash", {"command": "echo hi", "timeout": over * 1000})
        assert result["error"]["code"] == "invalid_params"
        result = tools.execute("Bash", {"command": "echo hi", "timeout_ms": 900000})
        assert result["error"]["code"] == "invalid_params"
        assert "timeout" in result["error"]["message"] and "600" in result["error"]["message"]

        started = time.monotonic()
        result = tools.execute("Bash", {"command": "sleep 4; echo late", "timeout_ms": 1000})
        assert time.monotonic() - started < 3
        assert ok(result)["backgrounded"] is True
        assert result["note"] == (
            "Parameter 'timeout' was sent as {\"timeout_ms\": 1000} and applied as 1."
        )
    finally:
        tools.close()


def test_bash_excess_seconds_keep_command_in_foreground(workspace: Path) -> None:
    tools = make_tools(workspace)
    tools.set_run_limits(RunBashLimits.from_env())
    try:
        result = tools.execute("Bash", {"command": "sleep 4; echo late", "timeout": 900})
        data = ok(result)
        assert data["exit_code"] == 0 and data["stdout"] == "late\n"
        assert "backgrounded" not in data and tools.background.running_count == 0
        assert "900 seconds" in result["note"] and "capped at 600 seconds" in result["note"]
    finally:
        tools.close()


@pytest.mark.parametrize(
    "default,maximum,expected",
    [
        ("0", "invalid", (600, 7200)),
        ("650000", "3000000", (650, 7200)),
        ("9000000", "7200000", (9000, 9000)),
        ("invalid", "14400000", (600, 14400)),
    ],
)
def test_run_background_limits_match_schema_and_validation(
    workspace, monkeypatch, default, maximum, expected
):
    monkeypatch.setenv("BASH_DEFAULT_TIMEOUT_MS", default)
    monkeypatch.setenv("BASH_MAX_TIMEOUT_MS", maximum)
    limits = RunBashLimits.from_env()
    assert (limits.default, limits.maximum) == expected
    tools = make_tools(workspace)
    tools.set_run_limits(limits)
    schema = next(s for s in tools.schemas() if s["name"] == "Bash")
    wait = schema["parameters"]["properties"]["timeout"]["description"]
    assert "seconds" in wait and "range 1-600" in wait
    assert schema["parameters"]["properties"]["background_timeout"]["maximum"] == expected[1]
    assert "24-hour" not in str(schema)
    for invalid in (0, True, expected[1] + 1):
        result = tools.execute(
            "Bash", {"command": _command("true", "exit 0"), "background_timeout": invalid}
        )
        assert result["error"]["code"] == "invalid_params"
    tools.set_run_limits(None)
    assert next(s for s in tools.schemas() if s["name"] == "Bash") == BASH_SCHEMA


def test_run_automatic_handoff_gets_full_background_budget(workspace, monkeypatch):
    monkeypatch.delenv("BASH_DEFAULT_TIMEOUT_MS", raising=False)
    monkeypatch.delenv("BASH_MAX_TIMEOUT_MS", raising=False)
    tools = make_tools(workspace)
    tools.set_run_limits(RunBashLimits.from_env())
    try:
        started = ok(tools.execute("Bash", {"command": "sleep 30", "timeout": 1}))
        assert started["hard_timeout_seconds"] == 600
        tools.background.stop_for_model(started["command_id"])
        tools.background.pop_next_delivery()
        second = ok(
            tools.execute(
                "Bash",
                {
                    "command": "sleep 30",
                    "background": True,
                    "background_timeout": 1,
                },
            )
        )
        assert second["foreground_wait_seconds"] == second["hard_timeout_seconds"] == 1
        deadline = time.monotonic() + 5
        while not tools.background.has_pending_deliveries and time.monotonic() < deadline:
            time.sleep(0.02)
        notification = tools.background.pop_next_delivery()
        assert notification.command_id == second["command_id"] and notification.timed_out
        assert notification.duration_ms >= 1900
        _assert_pid_gone(second["pid"])
    finally:
        tools.close()


def test_bash_hard_timeout_kills_process_group_and_notifies(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reaching the hard runtime cap terminates the whole process group and
    notifies with ``timed_out: True``."""
    monkeypatch.setattr(agent_shell, "MAX_BASH_HARD_TIMEOUT_SECONDS", 2)
    tools = make_tools(workspace)
    try:
        data = ok(
            tools.execute(
                "Bash",
                {
                    "command": _command(
                        "sleep 30 & echo $! > child.pid; wait", _PS_CHILD + "$p.WaitForExit()"
                    ),
                    "timeout": 1,
                },
            )
        )
        assert data["backgrounded"] is True
        _wait_for_file(workspace / "child.pid")
        child_pid = int((workspace / "child.pid").read_text())

        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline and not tools.background.has_pending_deliveries:
            time.sleep(0.05)
        notif = tools.background.pop_next_delivery()
        assert notif is not None
        assert notif.timed_out is True
        assert isinstance(notif.exit_code, int) and (
            notif.exit_code == 1 if WINDOWS else notif.exit_code < 0
        )
        assert notif.note and "hard runtime limit" in notif.note
        assert "remaining child processes" not in notif.note
        _assert_pid_gone(child_pid)
    finally:
        tools.close()


def test_bash_standalone_hard_timeout_kills_process_group(workspace: Path) -> None:
    """Standalone BashTool (used by Goal deterministic checks) keeps strict
    hard-timeout termination at ``timeout``."""
    bash = BashTool(workspace.resolve())
    result = bash.execute(
        {
            "command": _command(
                "sleep 30 & echo $! > child.pid; wait", _PS_CHILD + "$p.WaitForExit()"
            ),
            "timeout": 1,
        }
    )
    assert result["ok"] is True
    data = result["data"]
    assert data["timed_out"] is True
    assert data["exit_code"] == 1 if WINDOWS else data["exit_code"] < 0
    assert "timeout" in data["note"]
    _assert_pid_gone(int((workspace / "child.pid").read_text()))


def test_bash_signal_exit_explained_in_note(workspace: Path) -> None:
    tools = make_tools(workspace)
    data = ok(
        tools.execute(
            "Bash", {"command": _command("kill -TERM $$", "cmd.exe /d /c exit 15"), "timeout": 10}
        )
    )
    assert data["timed_out"] is False
    if WINDOWS:
        assert data["exit_code"] == 15 and "signal" not in data.get("note", "")
        return
    assert data["exit_code"] == -15
    assert "signal" in data["note"]


# ---- output budgets ----------------------------------------------------------------


def test_bash_large_ascii_output_keeps_head_and_tail(workspace: Path) -> None:
    tools = make_tools(workspace)
    command = _command(
        "yes 'x-line' | head -c 300000; printf 'THE-END'",
        "[Console]::Write(('x-line' * 50000) + 'THE-END')",
    )
    result = tools.execute("Bash", {"command": command, "timeout": 30})
    data = ok(result)
    assert data["truncated"] is True
    assert "note" in data
    assert "bytes of output skipped" in data["stdout"]  # middle marked inline
    assert "x-line" in data["stdout"]  # the head survives
    assert "THE-END" in data["stdout"]  # the true tail survives (failure info)
    assert data["stdout"].endswith("THE-END")
    serialized = serialized_bytes(result)  # as the loop serializes the result
    assert serialized <= MAX_BASH_ENVELOPE_BYTES
    assert serialized <= LOOP_TOOL_RESULT_LIMIT  # never re-truncated by the loop


def test_bash_large_cjk_output_stays_within_loop_budget(workspace: Path) -> None:
    tools = make_tools(workspace)
    # 30000 CJK chars: 90 KB raw fits the stream buffer; the envelope budget
    # (60 KiB, measured as the loop serializes the result with CJK kept
    # unescaped) is what clips it.
    result = tools.execute(
        "Bash",
        {
            "command": _command('printf "雪%.0s" {1..30000}', "[Console]::Write('雪' * 30000)"),
            "timeout": 30,
        },
    )
    data = ok(result)
    assert data["truncated"] is True
    assert _BUDGET_MARK in data["stdout"]
    assert len(data["stdout"]) > 0
    serialized = serialized_bytes(result)
    assert serialized <= MAX_BASH_ENVELOPE_BYTES
    assert serialized <= LOOP_TOOL_RESULT_LIMIT  # never re-truncated by the loop


def test_bash_output_between_budget_and_head_cap_keeps_both_ends(workspace: Path) -> None:
    """Raw output that stayed whole inside the head buffer (between the 60 KiB
    envelope budget and the 64 KiB head cap) is clipped by halving the head
    first, so the END of the output survives together with its start - not
    only the head's start."""
    tools = make_tools(workspace)
    command = _command(
        "yes 'x-line' | head -c 63000; printf 'BUDGET-MARKER-END'",
        "[Console]::Write(('x-line' * 10500) + 'BUDGET-MARKER-END')",
    )
    result = tools.execute("Bash", {"command": command, "timeout": 30})
    data = ok(result)
    assert data["truncated"] is True
    assert _BUDGET_MARK in data["stdout"]
    assert data["stdout"].startswith("x-line")  # the start survives
    assert data["stdout"].endswith("BUDGET-MARKER-END")  # the end survives too
    assert serialized_bytes(result) <= MAX_BASH_ENVELOPE_BYTES


def test_bash_cjk_output_under_budget_returned_whole(workspace: Path) -> None:
    """CJK output measured as UTF-8 text fits the envelope budget: 17066
    characters are 51 KB raw, so nothing is clipped."""
    tools = make_tools(workspace)
    result = tools.execute(
        "Bash",
        {
            "command": _command('printf "雪%.0s" {1..17066}', "[Console]::Write('雪' * 17066)"),
            "timeout": 30,
        },
    )
    data = ok(result)
    assert data["truncated"] is False
    assert _BUDGET_MARK not in data["stdout"]
    assert len(data["stdout"]) == 17066
    assert data["stdout"].endswith("雪")
    assert serialized_bytes(result) <= MAX_BASH_ENVELOPE_BYTES


# ---- envelope clipping units ---------------------------------------------------------


def test_halve_head_splits_whole_head_stream() -> None:
    """A stream whose whole output stayed inside its head is split in two, so
    later clipping keeps the end of the output together with its start."""
    stream = _StreamText("a" * 100, "", skipped=0)
    _halve_head(stream)
    assert stream.head == "a" * 50
    assert stream.tail == "a" * 50


def test_halve_head_untouched_when_tail_or_skipped() -> None:
    tailed = _StreamText("a" * 100, "b" * 10, skipped=0)
    _halve_head(tailed)
    assert tailed.head == "a" * 100 and tailed.tail == "b" * 10
    skipped = _StreamText("a" * 100, "", skipped=10)
    _halve_head(skipped)
    assert skipped.head == "a" * 100 and skipped.tail == ""


def test_fit_envelope_shrinks_to_budget_and_keeps_both_ends() -> None:
    data: dict[str, Any] = {"command": "big", "exit_code": 0}
    out = _StreamText("o" * (60 * 1024), "", skipped=0)
    err = _StreamText("", "", skipped=0)
    assert _fit_envelope(data, out, err) is True
    assert _BUDGET_MARK in data["stdout"]
    assert data["stdout"].startswith("o")  # the start survives
    assert data["stdout"].endswith("o")  # the end survives
    assert serialized_bytes({"ok": True, "data": data}) <= MAX_BASH_ENVELOPE_BYTES
    small: dict[str, Any] = {"command": "echo", "exit_code": 0}
    out_small = _StreamText("hi\n", "", skipped=0)
    err_small = _StreamText("", "", skipped=0)
    assert _fit_envelope(small, out_small, err_small) is False
    assert out_small.text() == "hi\n"


@pytest.mark.parametrize(("small", "large"), [("stdout", "stderr"), ("stderr", "stdout")])
def test_bash_keeps_summary_when_other_stream_floods(
    workspace: Path, small: str, large: str
) -> None:
    summary = "START\n" + "result line 001\n" * 120 + "END\n"
    warning = "repeated warning 01\n"

    def emit(stream: str, text: str, count: int) -> str:
        redirect = " >&2" if stream == "stderr" else ""
        writer = "Error" if stream == "stderr" else "Out"
        return _command(
            f"printf '{text}%.0s' {{1..{count}}}{redirect}",
            f"[Console]::{writer}.Write('{text}' * {count})",
        )

    command = emit(small, summary, 1) + "; " + emit(large, warning, 10000)
    result = make_tools(workspace).execute("Bash", {"command": command})
    data = ok(result)
    assert data["exit_code"] == 0 and data["truncated"] is True
    assert data[small] == summary
    head, tail = data[large].split(_BUDGET_MARK)
    assert head.startswith(warning) and tail.startswith(warning) and tail.endswith(warning)
    assert "result-envelope budget" in data["note"]
    assert serialized_bytes(result) <= MAX_BASH_ENVELOPE_BYTES


def test_fit_envelope_protects_exact_half_of_usable_budget() -> None:
    half = (MAX_BASH_ENVELOPE_BYTES - agent_shell._ENVELOPE_MARGIN) // 2
    summary = "雪" * ((half - 2) // 3) + "x" * ((half - 2) % 3)
    assert serialized_bytes(summary) == half
    data: dict[str, Any] = {"exit_code": 0}
    assert _fit_envelope(data, _StreamText(summary, "", 0), _StreamText("w" * 60000, "", 0))
    assert data["stdout"] == summary
    assert _BUDGET_MARK in data["stderr"]
    assert serialized_bytes({"ok": True, "data": data}) <= MAX_BASH_ENVELOPE_BYTES


@pytest.mark.parametrize(
    ("head", "tail"),
    [
        ("a" * MAX_BASH_HEAD_BYTES, "雪" * 40000),
        ("雪" * (MAX_BASH_HEAD_BYTES // 3), "x" * 190000),
        ("x" * MAX_BASH_HEAD_BYTES, "\x00" * 90000),
        ("x" * (MAX_BASH_HEAD_BYTES - 2) + "EN", "D"),
    ],
)
def test_bash_clipping_preserves_mixed_width_ends_and_short_spills(head: str, tail: str) -> None:
    summary = "summary\n" * 3000
    data: dict[str, Any] = {"exit_code": 1}
    assert _fit_envelope(data, _StreamText(head, tail, 0), _StreamText(summary, "", 0))
    start, end = data["stdout"].split(_BUDGET_MARK)
    assert start.startswith(head[:20]) and end.endswith((head + tail)[-20:])
    assert data["stderr"] == summary
    assert serialized_bytes({"ok": True, "data": data}) <= MAX_BASH_ENVELOPE_BYTES


def test_bash_budget_includes_corrections_and_handoff_guidance(workspace: Path) -> None:
    command = _command("printf '%61320s' x", "[Console]::Write(' ' * 61319 + 'x')")
    tools = make_tools(workspace)
    result = tools.execute("Bash", {"command": command, "timeout": 900})
    data = ok(result)
    assert "capped at 600 seconds" in result["note"]
    assert data["truncated"] and data["stdout"].endswith("x")
    assert data["stdout"].count(_BUDGET_MARK) == 1
    assert serialized_bytes(result) <= MAX_BASH_ENVELOPE_BYTES

    result = tools.execute("Bash", {"command": command, "雪" * 2000: True})
    result["note"] += " Use TaskStop with task_id bg-1."
    agent_shell.fit_bash_notes(result)
    assert "Ignored unexpected" in result["note"] and "TaskStop" in result["note"]
    assert ok(result)["stdout"].count(_BUDGET_MARK) == 1
    assert serialized_bytes(result) <= MAX_BASH_ENVELOPE_BYTES


def test_bash_both_streams_flood_without_deadlock(workspace: Path) -> None:
    tools = make_tools(workspace)
    command = _command(
        "yes 'out-line' | head -c 300000 & yes 'err-line' | head -c 300000 >&2; wait",
        "1..100 | ForEach-Object { [Console]::Write('out-line' * 375); [Console]::Error.Write('err-line' * 375) }",
    )
    result = tools.execute("Bash", {"command": command, "timeout": 20})
    data = ok(result)
    assert data["exit_code"] == 0
    assert data["timed_out"] is False
    assert data["truncated"] is True
    assert "bytes of output skipped" in data["stdout"]
    assert "bytes of output skipped" in data["stderr"]
    assert "out-line" in data["stdout"]
    assert "err-line" in data["stderr"]
    assert serialized_bytes(result) <= LOOP_TOOL_RESULT_LIMIT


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
    command = _command(
        "python3 -c \"import sys; sys.stdout.write('x' * 65535 + '雪' + 'y' * 40)\"",
        "[Console]::Write(('x' * 65535) + '雪' + ('y' * 40))",
    )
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
            {
                "command": _command(
                    "echo through-dup; echo err 1>&2",
                    "echo through-dup; [Console]::Error.WriteLine('err')",
                ),
                "timeout": 10,
            },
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


# ---- process group cleanup ----------------------------------------------------------


def test_bash_background_child_does_not_outlive_call(workspace: Path) -> None:
    tools = make_tools(workspace)
    started = time.monotonic()
    result = tools.execute(
        "Bash",
        {
            "command": _command(
                "sleep 30 & echo $! > child.pid; echo started", _PS_CHILD + "echo started"
            ),
            "timeout": 10,
        },
    )
    elapsed = time.monotonic() - started
    data = ok(result)
    assert "terminated remaining child processes" in data["note"]
    assert _command("SIGTERM", "TerminateJobObject") in data["note"]
    assert data["note"].rstrip(".") in tool_result_text("Bash", result_json(result))
    assert {key: value for key, value in data.items() if key != "note"} == {
        "exit_code": 0,
        "stdout": "started\n",
        "stderr": "",
        "timed_out": False,
        "truncated": False,
    }
    assert elapsed < 3.0  # must not wait for the background child
    _assert_pid_gone(int((workspace / "child.pid").read_text()))


def test_nohup_cleanup_reaches_model_with_clipped_output_and_nonzero_exit(workspace: Path) -> None:
    tools = make_tools(workspace)
    # Even the note must fit the budget when the output alone almost fills it.
    command = (
        "nohup sleep 30 > child.log 2>&1 & echo $! > child.pid; "
        f"printf '%{MAX_BASH_ENVELOPE_BYTES - 160}s' x; echo started; exit 1"
    )
    if WINDOWS:
        command = (
            _PS_CHILD
            + f"[Console]::Write('x' * {MAX_BASH_ENVELOPE_BYTES - 160}); echo started; exit 1"
        )
    result = tools.execute("Bash", {"command": command, "background": True})
    data = ok(result)
    assert data["exit_code"] == 1 and data["truncated"]
    assert serialized_bytes(result) <= MAX_BASH_ENVELOPE_BYTES
    text = tool_result_text("Bash", result_json(result))
    assert "started" in text and "Exit code: 1" in text
    assert "clipped" in text and "terminated remaining child processes" in text
    _assert_pid_gone(int((workspace / "child.pid").read_text()))


def test_waited_child_needs_no_cleanup_note(workspace: Path) -> None:
    result = make_tools(workspace).execute(
        "Bash",
        {
            "command": _command(
                "echo hi & wait",
                "Start-Process cmd.exe -ArgumentList '/d /c echo hi' -NoNewWindow -Wait",
            )
        },
    )
    assert ok(result)["stdout"] == "hi\n"
    assert "note" not in ok(result)


def test_cleanup_reports_escalation_for_child_ignoring_sigterm(workspace: Path) -> None:
    command = (
        "(trap '' TERM; touch ready; exec sleep 30) & echo $! > child.pid; "
        "while [ ! -f ready ]; do sleep 0.02; done"
    )
    command = _command(command, _PS_CHILD)
    data = ok(make_tools(workspace).execute("Bash", {"command": command}))
    assert _command("SIGTERM, then SIGKILL", "TerminateJobObject") in data["note"]
    _assert_pid_gone(int((workspace / "child.pid").read_text()))


def test_cleanup_rechecks_transient_permission_error_after_signal(workspace, monkeypatch):
    bash = BashTool(workspace)
    proc = Mock(pid=123)
    killpg = Mock(side_effect=[None, None, PermissionError(), ProcessLookupError()])
    monkeypatch.setattr(agent_shell.pp, "signal_group", killpg)
    note = bash._terminate_survivors(proc)
    assert note and "terminated" in note and _command("SIGTERM", "TerminateJobObject") in note
    assert [call.args[1] for call in killpg.call_args_list] == [0, signal.SIGTERM, 0, 0]

    # The child exited by itself between the initial probe and SIGTERM.
    killpg.side_effect = [None, ProcessLookupError(), ProcessLookupError()]
    assert bash._terminate_survivors(proc) is None

    killpg.side_effect = [None, None, OSError()]
    note = bash._terminate_survivors(proc)
    assert (
        note and "could not confirm" in note and _command("SIGTERM", "TerminateJobObject") in note
    )


def test_bash_setsid_escapee_holding_pipe_returns_bounded(workspace: Path) -> None:
    """A setsid-escaped process holding the pipe cannot be killed, but the
    call still returns bounded instead of blocking on its pipes."""
    tools = make_tools(workspace)
    if WINDOWS:
        # Windows Job Objects prevent POSIX-style setsid escape; this unit check
        # covers _drain's stop flag only because Windows pipe handles cannot be
        # verified E2E on macOS.
        reader, writer = os.pipe()
        stop = threading.Event()
        thread = threading.Thread(
            target=agent_shell._drain, args=(reader, _StreamBuffer(16, 16), stop)
        )
        try:
            thread.start()
            time.sleep(0.1)
            assert thread.is_alive()
            stop.set()
            thread.join(timeout=1)
            assert not thread.is_alive()
        finally:
            os.close(writer)
        return
    escapee = (
        'python3 -c "import os, signal, time;'
        " signal.signal(signal.SIGTERM, signal.SIG_IGN); os.setsid();"
        " open('ready', 'w').close(); time.sleep(20)\""
    )
    command = (
        f"{escapee} & echo $! > child.pid; while [ ! -f ready ]; do sleep 0.02; done; echo started"
    )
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
    assert "note" not in data


def test_bash_non_utf8_output_is_replaced_not_fatal(workspace: Path) -> None:
    tools = make_tools(workspace)
    data = ok(
        tools.execute(
            "Bash",
            {
                "command": _command(
                    "printf '\\xff\\xfe'; exit 1",
                    "[Console]::OpenStandardOutput().Write([byte[]](255,254),0,2); exit 1",
                )
            },
        )
    )
    assert data["exit_code"] == 1
    assert data["stdout"] == "\ufffd\ufffd"
    assert data["truncated"] is False


# ---- interruption --------------------------------------------------------------------


def test_bash_interrupt_stops_command_and_children(workspace: Path) -> None:
    tools = make_tools(workspace)
    command = _command(
        "echo $$ > self.pid; sleep 30 & echo $! > child.pid; wait", _PS_CHILD + "$p.WaitForExit()"
    )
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
    assert data["exit_code"] == 1 if WINDOWS else data["exit_code"] < 0
    assert "remaining child processes" not in data["note"]
    _assert_pid_gone(int((workspace / "self.pid").read_text()))
    _assert_pid_gone(int((workspace / "child.pid").read_text()))


def test_bash_interrupt_during_startup_still_kills(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An interrupt that arrives while the command is spawning is not lost."""
    tool = BashTool(workspace.resolve())
    real_spawn = agent_shell.pp.spawn_managed

    def spawn_with_race(*args: Any, **kwargs: Any) -> Any:
        proc = real_spawn(*args, **kwargs)
        tool.interrupt()  # arrives after spawn, before proc is registered
        return proc

    monkeypatch.setattr(agent_shell.pp, "spawn_managed", spawn_with_race)
    outcome: dict[str, Any] = {}

    def run() -> None:
        outcome["result"] = tool.execute({"command": "sleep 5", "timeout": 10})

    worker = threading.Thread(target=run)
    worker.start()
    worker.join(timeout=4)
    assert not worker.is_alive()
    data = ok(outcome["result"])
    assert data["timed_out"] is False
    assert data["exit_code"] == 1 if WINDOWS else data["exit_code"] < 0


def test_bash_concurrent_execution_and_interrupt_stops_all(workspace: Path) -> None:
    """Multiple foreground Bash calls run concurrently and one interrupt stops every group."""
    tools = make_tools(workspace)
    outcomes: dict[int, dict[str, Any]] = {}
    threads: list[threading.Thread] = []
    for idx in range(3):
        cmd = _command(
            f"echo $$ > p{idx}.pid; sleep 30 & echo $! > c{idx}.pid; wait",
            powershell_child(f"c{idx}.pid", f"p{idx}.pid") + "$p.WaitForExit()",
        )

        def run(i: int = idx, command: str = cmd) -> None:
            outcomes[i] = tools.execute("Bash", {"command": command, "timeout": 30})

        worker = threading.Thread(target=run)
        worker.start()
        threads.append(worker)

    for idx in range(3):
        _wait_for_file(workspace / f"p{idx}.pid")
        _wait_for_file(workspace / f"c{idx}.pid")
    tools.interrupt()
    for worker in threads:
        worker.join(timeout=5)
        assert not worker.is_alive()
    for idx in range(3):
        data = ok(outcomes[idx])
        assert data["timed_out"] is False
        assert data["exit_code"] == 1 if WINDOWS else data["exit_code"] < 0
        _assert_pid_gone(int((workspace / f"p{idx}.pid").read_text()))
        _assert_pid_gone(int((workspace / f"c{idx}.pid").read_text()))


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
