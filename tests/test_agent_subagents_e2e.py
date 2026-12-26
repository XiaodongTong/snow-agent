"""Real CLI and PTY coverage of subagent continuations and shutdown."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from test_agent_first_run_e2e import LocalEndpoints, PtyCli, _chat_env, _press, _sse_delta
from test_agent_interrupt_e2e import _PID_COMMAND, _wait_pid_files, _wait_pid_gone

pytestmark = [pytest.mark.e2e]


def reply(text: str) -> list[str]:
    return [_sse_delta({"content": text}), _sse_delta({}, finish_reason="stop"), "data: [DONE]\n\n"]


def tool(name: str, **params) -> list[str]:
    return [
        _sse_delta({"tool_calls": [{
            "index": 0,
            "id": f"call-{name}",
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(params)},
        }]}),
        _sse_delta({}, finish_reason="tool_calls"),
        "data: [DONE]\n\n",
    ]


def run_cli(env: dict[str, str], workspace: Path, *arguments: str):
    return subprocess.run(
        [sys.executable, "-m", "snow_agent", *arguments, "--json"],
        cwd=workspace,
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


class DeliveryEndpoints(LocalEndpoints):
    def __init__(self, *, auto_release: bool = True):
        self.auto_release = auto_release
        self.release_child = threading.Event()
        super().__init__()

    def chat_stream_chunks(self, body):
        messages = body["messages"]
        latest = messages[-1]
        assert messages[0]["role"] == "system"
        if not any(tool["function"]["name"] == "Subagent" for tool in body["tools"]):
            assert messages[0]["content"].startswith("Investigate the assigned question.")
            assert latest["content"] == "Find the evidence"
            assert self.release_child.wait(5)
            return reply("child evidence")
        if latest["role"] == "tool":
            # A subagent's result stays a JSON envelope; the result of a
            # workspace tool reaches the model as plain text.
            if latest["content"].startswith("{"):
                assert json.loads(latest["content"])["data"]["status"] == "started"
                if self.auto_release:
                    self.release_child.set()
                return reply("initial response")
            assert latest["content"] == "Created file delivered.txt"
            return reply("evidence integrated")
        if latest["content"].startswith("[Background Subagent Completed:"):
            assert "child evidence" in latest["content"]
            return tool("Write", file_path="delivered.txt", content="delivered\n")
        return tool("Subagent", role="explore", task="Find the evidence", background=True)


@pytest.mark.parametrize("goal", [False, True], ids=["run", "goal"])
def test_foreground_cli_waits_for_subagent_delivery_before_return_or_checks(tmp_path, goal):
    endpoints = DeliveryEndpoints()
    try:
        env = _chat_env(tmp_path / "config", endpoints)
        args = ("--goal", "Show evidence", "--check", "test -f delivered.txt", "--no-review")
        result = run_cli(env, tmp_path, "agent", "run", *(args if goal else ("Evidence",)))
        assert result.returncode == 0, result.stderr + result.stdout
        payload = json.loads(result.stdout)
        assert payload["reply"] == "evidence integrated"
        assert (tmp_path / "delivered.txt").read_text() == "delivered\n"
        assert {p.name for p in (tmp_path / "config" / "subagent").iterdir()} == {
            "browser", "explore", "general",
        }
        listed = run_cli(env, tmp_path, "agent", "sessions", "list")
        assert listed.returncode == 0, listed.stdout + listed.stderr
        sessions = json.loads(listed.stdout)["sessions"]
        assert len(sessions) == 1
        assert not (tmp_path / "config" / "tasks.sqlite3").exists()
    finally:
        endpoints.release_child.set()
        endpoints.stop()


@pytest.mark.skipif(os.name != "posix", reason="the PTY harness is POSIX-only")
def test_idle_chat_opens_a_new_turn_for_a_completed_subagent(tmp_path):
    endpoints = DeliveryEndpoints(auto_release=False)
    cli = None
    try:
        env = _chat_env(tmp_path / "config", endpoints)
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        cli = PtyCli(["agent", "chat"], env=env, cwd=workspace)
        cli.wait_for("/workspace", timeout=10)
        _press(cli, "start background child", "\r")
        cli.wait_for("initial response", timeout=10)
        endpoints.release_child.set()
        cli.wait_for("evidence integrated", timeout=10)
        requests = endpoints.chat_requests
        continuation = [
            body for body in requests
            if body["messages"][-1]["content"].startswith("[Background Subagent Completed:")
        ]
        assert len(continuation) == 1
        messages = continuation[0]["messages"]
        assert messages[-2] == {"role": "assistant", "content": "initial response"}
        assert "child evidence" in messages[-1]["content"]
        _press(cli, "/exit", "\r")
        assert cli.wait_exit(timeout=10) == 0
    finally:
        endpoints.release_child.set()
        if cli:
            cli.close()
        endpoints.stop()


class CancellationEndpoints(LocalEndpoints):
    def chat_stream_chunks(self, body):
        messages = body["messages"]
        latest = messages[-1]
        assert messages[0]["role"] == "system"
        if not any(tool["function"]["name"] == "Subagent" for tool in body["tools"]):
            assert messages[0]["content"].startswith("Complete the assigned task")
            if latest["content"] == "leaf":
                return tool("Bash", command=_PID_COMMAND, timeout=120)
            return reply("unexpected child continuation")
        if latest["role"] == "tool":
            return reply("parent is idle")
        if latest["content"].startswith("[Background Subagent Completed:"):
            assert '"status": "cancelled"' in latest["content"]
            return reply("cancellation acknowledged")
        if latest["content"] == "start children":
            return tool("Subagent", role="general", task="leaf", background=True)
        if latest["content"] == "normal turn":
            return reply("ordinary response")
        return reply("saved conversation")


@pytest.mark.skipif(os.name != "posix", reason="the PTY harness is POSIX-only")
@pytest.mark.parametrize("action", ["ctrl+c", "/new", "/resume", "/exit"])
def test_chat_preserves_descendants_until_explicit_stop(tmp_path, action):
    endpoints = CancellationEndpoints()
    cli = None
    try:
        env = _chat_env(tmp_path / "config", endpoints)
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        saved_id = None
        if action == "/resume":
            saved = run_cli(env, workspace, "agent", "run", "create saved conversation")
            assert saved.returncode == 0, saved.stderr + saved.stdout
            saved_id = json.loads(saved.stdout)["session_id"]
        cli = PtyCli(["agent", "chat"], env=env, cwd=workspace)
        cli.wait_for("/workspace", timeout=10)
        _press(cli, "start children", "\r")
        pids = _wait_pid_files(workspace)
        cli.wait_for("parent is idle", timeout=10)

        if action == "ctrl+c":
            _press(cli, "\x03")
            cli.wait_for("Turn stopped", timeout=10)
            assert not any(
                "Background Subagent Completed" in str(body)
                for body in endpoints.chat_requests
            )
            _press(cli, "\r")
            cli.wait_for("cancellation acknowledged", timeout=10)
        elif action == "/exit":
            _press(cli, "/exit", "\r")
            cli.wait_for("Task still running", timeout=10)
            _press(cli, "\x03")
            assert cli.wait_exit(timeout=10) == 0
        else:
            sessions = run_cli(env, workspace, "agent", "sessions", "list")
            rows = json.loads(sessions.stdout)["sessions"]
            original, = [row["session_id"] for row in rows if row.get("live") == "background"]
            switch = f"/resume {saved_id}" if saved_id else action
            _press(cli, switch, "\r")
            cli.wait_for("saved conversation" if saved_id else "kept on disk", timeout=10)
            _press(cli, "normal turn", "\r")
            cli.wait_for("ordinary response", timeout=10)
            newest = endpoints.chat_requests[-1]["messages"]
            assert "Background Subagent Completed" not in repr(newest)
            assert not any("start children" in str(message) for message in newest)
            for pid in pids:
                os.kill(pid, 0)
            stopped = run_cli(env, workspace, "agent", "sessions", "stop", original)
            assert stopped.returncode == 0, stopped.stdout + stopped.stderr
        for pid in pids:
            _wait_pid_gone(pid)
        if action != "/exit":
            _press(cli, "/exit", "\r")
            assert cli.wait_exit(timeout=10) == 0
    finally:
        if cli:
            cli.close()
        endpoints.stop()
