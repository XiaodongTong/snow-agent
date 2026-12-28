"""Interrupting a running Bash command through the real CLI processes.

Composes the real chain - ``python -m snow_agent agent chat`` / ``agent run``
under a pseudo-terminal, the real loop, workspace tools and Bash runner -
against a local scripted OpenAI-protocol endpoint whose first turn issues
one Bash call that records its own pid and a child's pid into the workspace
and then waits. Ctrl+C must interrupt the running command and its process
group, print the cancelled outcome and leave no process behind; a scripted
model with more than twelve tool rounds must finish with its answer and the
changed files (services level, in process).
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from _platform_checks import powershell_child, shell_command
from test_agent_first_run_e2e import (
    LocalEndpoints,
    PtyCli,
    _chat_env,
    _press,
    _sse_delta,
    _wait_chat_requests,
)

pytestmark = pytest.mark.e2e
_pty = pytest.mark.skipif(os.name != "posix", reason="the PTY harness is POSIX-only")

_CTRL_C = "\x03"

#: The scripted command: the Bash process and one background child both
#: write their pids into the workspace, then the command blocks on the child.
_PID_COMMAND = shell_command(
    "echo $$ > self.pid; sleep 30 & echo $! > child.pid; wait",
    powershell_child("child.pid", "self.pid") + "$p.WaitForExit()",
)


def _wait_pid_files(workspace: Path, *, timeout: float = 15.0) -> tuple[int, int]:
    """Wait until the scripted command has written both pid files."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if (workspace / "self.pid").exists() and (workspace / "child.pid").exists():
            return (
                int((workspace / "self.pid").read_text()),
                int((workspace / "child.pid").read_text()),
            )
        time.sleep(0.05)
    pytest.fail("the Bash command never wrote its pid files")


def _wait_pid_gone(pid: int, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except OSError:
            return
        time.sleep(0.05)
    pytest.fail(f"pid {pid} survived the interrupt")


class BashTurnEndpoints(LocalEndpoints):
    """Endpoint whose first chat turn is one blocking Bash tool call."""

    def chat_stream_chunks(self, body: dict) -> list[str]:
        if len(self.chat_requests) == 1:
            args = json.dumps({"command": _PID_COMMAND, "timeout": 120})
            return [
                _sse_delta(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call-bash-interrupt-1",
                                "type": "function",
                                "function": {"name": "Bash", "arguments": args},
                            }
                        ]
                    }
                ),
                _sse_delta({}, finish_reason="tool_calls"),
                "data: [DONE]\n\n",
            ]
        return [
            _sse_delta({"content": "unexpected second request"}),
            _sse_delta({}, finish_reason="stop"),
            "data: [DONE]\n\n",
        ]


@_pty
def test_chat_ctrl_c_interrupts_running_command_and_exits_cleanly(
    tmp_path: Path,
) -> None:
    """ctrl+c during a running Bash kills command and child, prints the
    cancelled note, keeps the TUI alive and then exits cleanly (code 0)."""
    endpoints = BashTurnEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cli = PtyCli(["agent", "chat"], env=_chat_env(config_dir, endpoints), cwd=workspace)
    try:
        cli.wait_for("/workspace")
        _press(cli, "run the command", gap=0.3)
        _press(cli, "\r", gap=0.3)
        self_pid, child_pid = _wait_pid_files(workspace)
        assert cli.proc.poll() is None

        _press(cli, _CTRL_C)  # stops the running turn (and its exit window)
        started = time.monotonic()
        plain = ""
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            raw = cli.raw_output()
            stripped = raw.decode("utf-8", "replace")
            plain = stripped
            if "turn cancelled." in plain:
                break
            time.sleep(0.1)
        assert "turn cancelled." in plain, f"tail:\n{plain[-800:]}"
        assert time.monotonic() - started < 10.0  # not the 120s Bash timeout
        _wait_pid_gone(self_pid)
        _wait_pid_gone(child_pid)
        assert cli.proc.poll() is None  # the TUI survived the cancel
        assert len(endpoints.chat_requests) == 1  # the cancelled turn stopped

        # The stop already opened the exit window: the next ctrl+c exits.
        _press(cli, _CTRL_C)
        exit_code = cli.wait_exit(timeout=10)
        assert exit_code == 0, f"the interrupted chat exited with {exit_code}"
    finally:
        cli.close()
        endpoints.stop()
    # The CLI ran in its own process group; after exit nothing may remain.
    try:
        os.killpg(cli.proc.pid, 0)
    except ProcessLookupError:
        pass
    else:
        pytest.fail("the chat process group still has members after exit")


@_pty
def test_agent_run_ctrl_c_interrupts_running_command(tmp_path: Path) -> None:
    """Ctrl+C during ``agent run`` exits the CLI within seconds and leaves
    neither the command nor its child alive."""
    endpoints = BashTurnEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cli = PtyCli(
        ["agent", "run", "run the command"],
        env=_chat_env(config_dir, endpoints),
        cwd=workspace,
        foreground=True,  # the ctrl+c byte must become SIGINT, like a shell run
    )
    try:
        self_pid, child_pid = _wait_pid_files(workspace)
        assert cli.proc.poll() is None
        _press(cli, _CTRL_C)
        exit_code = cli.wait_exit(timeout=10)
        assert exit_code is not None, "agent run ignored ctrl+c"
        _wait_pid_gone(self_pid)
        _wait_pid_gone(child_pid)
    finally:
        if cli.proc.poll() is None:
            cli.close()
        else:
            cli.close_master()
        endpoints.stop()


@_pty
def test_agent_run_goal_ctrl_c_interrupts_running_check(tmp_path: Path) -> None:
    """Ctrl+C while a goal's deterministic ``--check`` command is running
    stops that command's process group at once and ends the CLI with
    ``goal_cancelled``; it must never wait for the check to end on its own."""
    endpoints = LocalEndpoints()  # the worker round answers at once; the check blocks
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cli = PtyCli(
        [
            "agent", "run",
            "--goal", "wait for the pass file",
            "--check", _PID_COMMAND,
            "--no-review",
            "--json",
        ],
        env=_chat_env(config_dir, endpoints),
        cwd=workspace,
        foreground=True,  # the ctrl+c byte must become SIGINT, like a shell run
    )
    try:
        self_pid, child_pid = _wait_pid_files(workspace)
        assert cli.proc.poll() is None
        # The check follows the worker's first reply directly.
        (worker,) = endpoints.chat_requests
        assert worker["tools"]
        _press(cli, _CTRL_C)
        started = time.monotonic()
        exit_code = cli.wait_exit(timeout=10)
        assert exit_code == 1, f"agent run --goal exited with {exit_code} after ctrl+c"
        assert time.monotonic() - started < 10.0  # not the 120s check timeout
        _wait_pid_gone(self_pid)
        _wait_pid_gone(child_pid)
        assert '"goal_cancelled"' in cli.screen_text()
    finally:
        if cli.proc.poll() is None:
            cli.close()
        else:
            cli.close_master()
        endpoints.stop()
    # The CLI ran in its own process group; after exit nothing may remain.
    try:
        os.killpg(cli.proc.pid, 0)
    except ProcessLookupError:
        pass
    else:
        pytest.fail("the agent run process group still has members after exit")


@_pty
def test_agent_run_goal_ctrl_c_interrupts_worker_command(tmp_path: Path) -> None:
    """Ctrl+C while the goal's worker turn runs a command stops that command
    and its child and ends the CLI with ``goal_cancelled``: the loop's signal
    handler interrupts the worker turn, which never counts as a finished round."""
    endpoints = BashTurnEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cli = PtyCli(
        [
            "agent", "run",
            "--goal", "run the command",
            "--check", "true",
            "--no-review",
            "--json",
        ],
        env=_chat_env(config_dir, endpoints),
        cwd=workspace,
        foreground=True,  # the ctrl+c byte must become SIGINT, like a shell run
    )
    try:
        self_pid, child_pid = _wait_pid_files(workspace)
        assert cli.proc.poll() is None
        _press(cli, _CTRL_C)
        started = time.monotonic()
        exit_code = cli.wait_exit(timeout=10)
        assert exit_code == 1, f"agent run --goal exited with {exit_code} after ctrl+c"
        assert time.monotonic() - started < 10.0  # not the 120s Bash timeout
        _wait_pid_gone(self_pid)
        _wait_pid_gone(child_pid)
        assert '"goal_cancelled"' in cli.screen_text()
        assert len(endpoints.chat_requests) == 1  # no second round after the stop
    finally:
        if cli.proc.poll() is None:
            cli.close()
        else:
            cli.close_master()
        endpoints.stop()


# ---- more than twelve model requests in one turn (services level) ----------


def test_services_run_task_finishes_past_twelve_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """13 tool rounds plus one Write round still complete with answer+files."""
    from snow_agent.core import agent_loop, services
    from snow_agent.core.model_adapter import (
        AssistantDone,
        StreamDone,
    )
    from snow_agent.core.model_adapter import TextDelta as AdapterTextDelta
    from snow_agent.core.model_adapter import (
        ToolCall as AdapterToolCall,
    )

    config_dir = tmp_path / "llm"
    config_dir.mkdir()
    (config_dir / "k.env").write_text("services-key\n", encoding="utf-8")
    (config_dir / "models.yaml").write_text(
        """\
default_model: gpt-6-luna
models:
  - id: gpt-6-luna
    provider: openai
    protocol: openai
    base_url: https://api.example.com/v1
    model: gpt-6-luna
    api_key_file: k.env
""",
        encoding="utf-8",
    )
    workspace = tmp_path / "ws"
    (workspace / "notes").mkdir(parents=True)
    (workspace / "out").mkdir()

    glob_call = AdapterToolCall(
        call_id="call_glob", name="Glob", arguments={"pattern": "notes/*.md"}
    )
    write_call = AdapterToolCall(
        call_id="call_write",
        name="Write",
        arguments={"path": "out/late.md", "content": "after thirteen rounds"},
    )

    def tool_request(call) -> list:
        message = {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": call.call_id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": json.dumps(call.arguments)},
                }
            ],
        }
        return [call, AssistantDone(message)]

    final_request = [
        AdapterTextDelta("Done after many rounds."),
        AssistantDone({"role": "assistant", "content": "Done after many rounds."}),
        StreamDone(),
    ]

    class ManyRoundsAdapter:
        """Serves 13 Glob rounds, then a Write round, then the answer."""

        def __init__(self) -> None:
            self.requests = 0

        def user_message(self, text: str) -> dict:
            return {"role": "user", "content": text}

        def tool_results_message(self, calls: Any, results: Any) -> list[dict]:
            return [
                {
                    "role": "tool",
                    "tool_call_id": call.call_id,
                    "content": json.dumps(result),
                }
                for call, result in zip(calls, results, strict=True)
            ]

        async def stream(self, history: Any, tools: Any, api_key: str, *, thinking: Any = None):
            self.requests += 1
            if self.requests <= 13:
                for event in tool_request(glob_call):
                    yield event
            elif self.requests == 14:
                for event in tool_request(write_call):
                    yield event
            else:
                for event in final_request:
                    yield event

    adapter = ManyRoundsAdapter()
    monkeypatch.setattr(agent_loop, "build_adapter", lambda _entry, *_args: adapter)
    result = services.agent_run_task(
        "many rounds please", str(config_dir / "models.yaml"), None, str(workspace)
    )
    assert adapter.requests == 15
    assert result["reply"] == "Done after many rounds."
    assert result["files"] == [{"path": "out/late.md", "change": "created"}]
    assert (workspace / "out" / "late.md").read_text(encoding="utf-8") == (
        "after thirteen rounds"
    )


# ---- mid-turn steer and queue through the real PTY ---------------------------------


class SteerTurnEndpoints(LocalEndpoints):
    """Turn 1 issues one finishing Bash call; later turns answer with text."""

    def chat_stream_chunks(self, body: dict) -> list[str]:
        count = len(self.chat_requests)
        if count == 1:
            args = json.dumps({"command": "sleep 4", "timeout": 60})
            return [
                _sse_delta(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call-steer-1",
                                "type": "function",
                                "function": {"name": "Bash", "arguments": args},
                            }
                        ]
                    }
                ),
                _sse_delta({}, finish_reason="tool_calls"),
                "data: [DONE]\n\n",
            ]
        reply = "steered reply" if count == 2 else "queued reply"
        return [
            _sse_delta({"content": reply}),
            _sse_delta({}, finish_reason="stop"),
            "data: [DONE]\n\n",
        ]


def _last_user_text(body: dict) -> str:
    for message in reversed(body["messages"]):
        if message.get("role") == "user":
            return str(message.get("content", ""))
    return ""


@_pty
def test_chat_steering_injects_at_boundary_and_queue_starts_next_turn(
    tmp_path: Path,
) -> None:
    """Steer rides request 2 after the tool result; the queue item rides
    request 3 as its own turn."""
    endpoints = SteerTurnEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cli = PtyCli(["agent", "chat"], env=_chat_env(config_dir, endpoints), cwd=workspace)
    try:
        cli.wait_for("/workspace")
        _press(cli, "run the command", gap=0.3)
        _press(cli, "\r", gap=0.3)
        cli.wait_for("Bash sleep 4")
        cli.wait_for("running… · ctrl+c stop")
        # Queue while Bash runs, then promote the same input with a second enter.
        _press(cli, "focus on the README", gap=0.2)
        _press(cli, "\r", gap=0.2)
        cli.wait_for("queued · focus on the README", timeout=3)
        assert len(endpoints.chat_requests) == 1
        cli.send("\r")
        cli.wait_for("steering...：focus on the README", timeout=3)
        # One enter leaves the follow-up queued until after the turn.
        _press(cli, "afterwards list tests", gap=0.2)
        _press(cli, "\r", gap=0.2)
        cli.wait_for("queued · afterwards list tests")

        # request 2: the steer injected after the paired tool result, and
        # never the queued item
        _wait_chat_requests(endpoints, 2)
        cli.wait_for("❯ focus on the README\n")
        second = endpoints.chat_requests[1]["messages"]
        assert _last_user_text(endpoints.chat_requests[1]) == "focus on the README"
        assert second[-2]["role"] == "tool"
        assert second[-3]["role"] == "assistant"
        assert "afterwards list tests" not in json.dumps(second)

        # the finished turn hands the idle boundary to the queued item:
        # request 3 continues the committed history (steer + reply kept) and
        # opens the queue item's own turn with a fresh assistant request
        _wait_chat_requests(endpoints, 3)
        third = endpoints.chat_requests[2]["messages"]
        assert _last_user_text(endpoints.chat_requests[2]) == "afterwards list tests"
        assert third[-2] == {"role": "assistant", "content": "steered reply"}
        cli.wait_for("queued reply")

        _press(cli, _CTRL_C, _CTRL_C)
        exit_code = cli.wait_exit(timeout=10)
        assert exit_code == 0, f"the chat exited with {exit_code}"
    finally:
        cli.close()
        endpoints.stop()


@_pty
def test_chat_steer_restarts_a_model_request_waiting_for_answer(tmp_path: Path) -> None:
    release_original = threading.Event()
    release_thinking = threading.Event()
    release_answer = threading.Event()
    release_finish = threading.Event()

    class WaitingEndpoints(LocalEndpoints):
        def chat_stream_chunks(self, body: dict):
            if _last_user_text(body) == "original request":
                release_original.wait(30)
                yield from super().chat_stream_chunks(body)
                return
            release_thinking.wait(15)
            yield _sse_delta({"reasoning_content": "reasoning after correction"})
            release_answer.wait(15)
            yield _sse_delta({"content": "Correction response.\n\n"})
            release_finish.wait(15)
            yield _sse_delta({}, finish_reason="stop")
            yield "data: [DONE]\n\n"

    endpoints = WaitingEndpoints()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cli = PtyCli(
        ["agent", "chat"], env=_chat_env(tmp_path / "config", endpoints), cwd=workspace
    )
    try:
        cli.wait_for("/workspace")
        cli.send_and_wait("original request", "original request")
        cli.send("\r")
        _wait_chat_requests(endpoints, 1)

        cli.send_and_wait("correction", "correction")
        before = len(cli.raw_output())
        cli.send("\r")
        cli.wait_for("queued · correction", after=before, timeout=5)
        assert len(endpoints.chat_requests) == 1
        cli.send("\r")
        cli.wait_for("steering...：correction", after=before, timeout=5)
        _wait_chat_requests(endpoints, 2)
        assert not release_original.is_set()
        second = endpoints.chat_requests[1]["messages"]
        assert second[-2:] == [
            {"role": "user", "content": "original request"},
            {"role": "user", "content": "correction"},
        ]

        cli.send_and_wait("queued next turn", "queued next turn")
        cli.send("\r")
        screen = cli.wait_for("queued · queued next turn", after=before, timeout=5)
        steered = screen[screen.index("steering...：correction"):]
        assert "❯ correction" not in steered and "enter steer" not in steered

        before_thinking = len(cli.raw_output())
        release_thinking.set()
        cli.wait_for("reasoning after correction", after=before_thinking, timeout=5)
        screen = cli.wait_for("enter steer", after=before_thinking, timeout=5)
        assert screen.index("❯ correction") < screen.index("enter steer")
        assert "Correction response." not in screen

        before_reply = len(cli.raw_output())
        release_answer.set()
        cli.wait_for("Correction response.", after=before_reply, timeout=5)
    finally:
        release_original.set()
        release_thinking.set()
        release_answer.set()
        release_finish.set()
        cli.close()
        endpoints.stop()


@_pty
def test_chat_queue_survives_ctrl_c_and_resumes_afterwards(tmp_path: Path) -> None:
    """ctrl+c during a running Bash keeps the queued item pending; enter
    resumes and the queue item starts as the next request."""
    endpoints = SteerTurnEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cli = PtyCli(["agent", "chat"], env=_chat_env(config_dir, endpoints), cwd=workspace)
    try:
        cli.wait_for("/workspace")
        _press(cli, "run the command", gap=0.3)
        _press(cli, "\r", gap=0.3)
        _wait_chat_requests(endpoints, 1)
        # queue while the Bash runs, then stop the turn
        _press(cli, "queued survives", gap=0.2)
        _press(cli, "\x0e", gap=0.2)
        cli.wait_for("queued · queued survives")
        _press(cli, _CTRL_C)
        started = time.monotonic()
        plain = ""
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            plain = cli.raw_output().decode("utf-8", "replace")
            if "turn cancelled." in plain:
                break
            time.sleep(0.1)
        assert "turn cancelled." in plain, f"tail:\n{plain[-800:]}"
        assert time.monotonic() - started < 10.0  # not the 60s Bash timeout
        # the queue item is kept pending behind the pause, nothing new runs
        cli.wait_for("paused (1 queued)")
        assert len(endpoints.chat_requests) == 1

        # an empty-draft enter resumes: the queue item becomes request 2
        _press(cli, "\r", gap=0.3)
        _wait_chat_requests(endpoints, 2)
        assert _last_user_text(endpoints.chat_requests[1]) == "queued survives"
        cli.wait_for("steered reply")  # the endpoints' scripted second reply

        _press(cli, _CTRL_C, _CTRL_C)
        exit_code = cli.wait_exit(timeout=10)
        assert exit_code == 0, f"the chat exited with {exit_code}"
    finally:
        cli.close()
        endpoints.stop()
