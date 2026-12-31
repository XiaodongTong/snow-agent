"""CLI acceptance tests for the built-in agent commands (plan §1, §5).

``agent run`` is exercised through two seams so no network and no provider
HTTP call happens: ``snow_agent.core.agent_loop.build_adapter`` is
patched with a scripted adapter (the real loop and workspace tools still
run), and ``snow_agent.core.agent_runtime.session.assembly.build_root_session``
is patched with a scripted session for the failure/cancellation envelopes.
Key material uses a planted fake marker; the hygiene test reuses the
log-capture pattern from ``tests/test_no_secret_leak.py``.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import shlex
import time
from pathlib import Path
from typing import Any

import pytest

from _platform_checks import assert_private, probe_pid, shell_command
from snow_agent.cli.app import run_cli
from snow_agent.core import agent_loop, agent_shell
from snow_agent.core.agent_loop import TurnCancelled, TurnFailed, TurnFinished
from snow_agent.core.agent_runtime import AgentRuntime
from snow_agent.core.agent_runtime.session import assembly as session_assembly
from snow_agent.core.agent_session_store import SessionStore
from snow_agent.core.agent_shell import RunBashLimits
from snow_agent.core.agent_tools import FileChange
from snow_agent.core.model_adapter import AssistantDone, StreamDone
from snow_agent.core.model_adapter import TextDelta as AdapterTextDelta
from snow_agent.core.model_adapter import ToolCall as AdapterToolCall

KEY_MARKER = "SNOW-TEST-KEY-MARKER-9f2a"

TWO_ENTRY_YAML = """\
default_model: gpt-6-luna
models:
  - id: gpt-6-luna
    provider: openai
    protocol: openai
    base_url: https://api.example.com/v1
    model: gpt-6-luna
    api_key_file: k.env

  - id: MiniMax-M3.1-flash
    provider: minimax
    protocol: anthropic
    base_url: https://api.minimaxi.com/anthropic
    model: MiniMax-M3.1-flash
    api_key_file: k.env
"""

WRITE_ARGS = {"path": "summary.md", "content": "created by fake model\n"}


def cli(capsys, *args: str) -> tuple[int, str, str]:
    code = run_cli(list(args))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def json_out(capsys, *args: str) -> tuple[int, dict]:
    code, out, err = cli(capsys, *args)
    return code, json.loads(out)


# ---- fixtures -------------------------------------------------------------------


@pytest.fixture
def models_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A two-entry models.yaml with a key file carrying the fake marker.

    ``agent run`` persists finished turns into the configuration directory's
    session store, so the fixture also isolates ``SNOW_AGENT_CONFIG_DIR``.
    """
    config_dir = tmp_path / "llm"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "k.env").write_text(KEY_MARKER + "\n", encoding="utf-8")
    yaml_path = config_dir / "models.yaml"
    yaml_path.write_text(TWO_ENTRY_YAML, encoding="utf-8")
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(tmp_path / "config"))
    return yaml_path


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    (ws / "notes").mkdir(parents=True)
    (ws / "notes" / "a.md").write_text("# notes\n", encoding="utf-8")
    return ws


class ScriptedAdapter:
    """ModelAdapter stand-in: first request issues one Write, second answers."""

    def __init__(self, entry: Any) -> None:
        self.entry = entry
        self.history_lengths: list[int] = []
        self.first_history: list[Any] | None = None

    def user_message(self, text: str) -> dict[str, Any]:
        return {"role": "user", "content": text}

    def tool_results_message(self, calls: Any, results: Any) -> list[dict[str, Any]]:
        return [
            {
                "role": "tool",
                "tool_call_id": call.call_id,
                "content": json.dumps(result),
            }
            for call, result in zip(calls, results, strict=True)
        ]

    def stream(
        self, history: Any, tools: Any, api_key: str, *, thinking: Any = None
    ) -> Any:
        self.history_lengths.append(len(history))
        if self.first_history is None:
            self.first_history = list(history)
        return self._respond()

    async def _respond(self) -> Any:
        if len(self.history_lengths) == 1:
            yield AdapterTextDelta("Writing ")
            yield AdapterToolCall(call_id="call_1", name="Write", arguments=WRITE_ARGS)
            yield AssistantDone(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "Write",
                                "arguments": json.dumps(WRITE_ARGS),
                            },
                        }
                    ],
                }
            )
            yield StreamDone()
        else:
            yield AdapterTextDelta("Done")
            yield AssistantDone({"role": "assistant", "content": "Done"})
            yield StreamDone()


@pytest.fixture
def scripted_adapter(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Patch the loop's build_adapter seam; the holder keeps the instance."""
    holder: dict[str, Any] = {}

    def factory(entry: Any, *_args: Any) -> ScriptedAdapter:
        adapter = ScriptedAdapter(entry)
        holder["adapter"] = adapter
        return adapter

    monkeypatch.setattr(agent_loop, "build_adapter", factory)
    return holder


class ScriptedSession:
    """Fake AgentSession for failure/cancellation envelopes."""

    def __init__(self, events: list[Any], tools: Any = None) -> None:
        self.events = list(events)
        self.tools = tools
        self.received: list[tuple[str, str]] = []
        self.cancel_requested = False

    async def run_turn(self, user_text: str, api_key: str) -> Any:
        self.received.append((user_text, api_key))
        for event in self.events:
            yield event

    def cancel(self) -> None:
        self.cancel_requested = True


@pytest.fixture
def scripted_session(monkeypatch: pytest.MonkeyPatch):
    """Patch the runtime's root-session factory; returns an event-script installer."""
    holders: list[ScriptedSession] = []

    def install(events: list[Any]):
        def factory(
            entry: Any, tools: Any, limits: Any = None, primer: str | None = None
        ) -> ScriptedSession:
            del primer
            session = ScriptedSession(events, tools)
            holders.append(session)
            return session

        monkeypatch.setattr(session_assembly, "build_root_session", factory)
        return holders

    return install


# ---- log capture (copied pattern from tests/test_no_secret_leak.py) --------------


class _LogBuffer:
    """In-memory view of the diagnostics log lines for one test."""

    def __init__(self, stream: io.StringIO) -> None:
        self._stream = stream

    def text(self) -> str:
        return self._stream.getvalue()

    def lines(self) -> list[str]:
        return [line for line in self.text().splitlines() if line.strip()]


@pytest.fixture
def log_capture():
    """Capture snow_agent diagnostics at INFO into a dedicated buffer."""
    logger = logging.getLogger("snow_agent")
    previous_level = logger.level
    previous_handlers = list(logger.handlers)
    for handler in previous_handlers:
        logger.removeHandler(handler)

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    buffer = _LogBuffer(stream)
    yield buffer

    logger.removeHandler(handler)
    for stale in list(logger.handlers):
        logger.removeHandler(stale)
    for original in previous_handlers:
        logger.addHandler(original)
    logger.setLevel(previous_level)


# ---- agent models -----------------------------------------------------------------


def test_agent_models_text_lists_configs(models_yaml: Path, capsys) -> None:
    code, out, err = cli(
        capsys, "agent", "models", "--config", str(models_yaml)
    )
    assert code == 0
    assert err == ""
    assert f"Model configs ({models_yaml}):" in out
    assert "gpt-6-luna" in out and "provider: openai" in out and "protocol: openai" in out
    assert "MiniMax-M3.1-flash" in out and "protocol: anthropic" in out
    assert "[default]" in out
    assert KEY_MARKER not in out and "k.env" not in out


def test_agent_models_json_shape_has_no_key_material(
    models_yaml: Path, capsys
) -> None:
    code, payload = json_out(
        capsys, "agent", "models", "--config", str(models_yaml), "--json"
    )
    assert code == 0
    assert payload["schema_version"] == 1
    assert payload["ok"] is True
    assert payload["config_path"] == str(models_yaml)
    models = payload["models"]
    assert [model["id"] for model in models] == [
        "gpt-6-luna",
        "MiniMax-M3.1-flash",
    ]
    assert models[0] == {
        "id": "gpt-6-luna",
        "provider": "openai",
        "provider_name": "openai",
        "protocol": "openai",
        "model": "gpt-6-luna",
        "reasoning": False,
        "reasoning_levels": [],
        "default_reasoning": None,
        "context_window": None,
        "default": True,
    }
    assert models[1]["default"] is False and models[1]["model"] == "MiniMax-M3.1-flash"
    assert KEY_MARKER not in json.dumps(payload)
    assert "api_key_file" not in json.dumps(payload) and "k.env" not in json.dumps(payload)


def test_agent_models_missing_config_returns_envelope(
    snow_config: Path, capsys
) -> None:
    code, payload = json_out(capsys, "agent", "models", "--json")
    assert code == 1
    assert payload["ok"] is False
    assert payload["error"]["code"] == "model_config_missing"
    assert any("--config" in step for step in payload["error"]["next_steps"])


def test_agent_models_invalid_config_returns_envelope(
    tmp_path: Path, capsys
) -> None:
    bad = tmp_path / "models.yaml"
    bad.write_text("models:\n  - id: only-id\n", encoding="utf-8")
    code, payload = json_out(capsys, "agent", "models", "--config", str(bad), "--json")
    assert code == 1
    assert payload["error"]["code"] == "model_config_invalid"


# ---- agent run ----------------------------------------------------------------------


def test_agent_run_skips_terminal_stdin(monkeypatch, capsys) -> None:
    terminal = io.StringIO("must not be read")
    monkeypatch.setattr(terminal, "isatty", lambda: True)
    monkeypatch.setattr("sys.stdin", terminal)
    code, payload = json_out(capsys, "agent", "run", "--json")
    assert code == 1 and payload["error"]["code"] == "invalid_arguments"
    assert terminal.tell() == 0


def test_agent_run_invalid_utf8(monkeypatch, capsys) -> None:
    stdin = io.TextIOWrapper(io.BytesIO(b"bad\xff"), encoding="utf-8", errors="surrogateescape")
    monkeypatch.setattr("sys.stdin", stdin)
    code, payload = json_out(capsys, "agent", "run", "--json")
    assert code == 1 and payload["error"]["code"] == "invalid_task_input"


@pytest.mark.parametrize("escaped", [False, True])
def test_agent_run_prompt_source(
    models_yaml, workspace, scripted_adapter, monkeypatch, capsys, escaped
) -> None:
    prompt = "--goal\n请总结项目"
    stdin = io.StringIO("ignored input" if escaped else prompt)
    monkeypatch.setattr("sys.stdin", stdin)
    code, payload = json_out(
        capsys, "agent", "run", "--config", str(models_yaml), "--cwd", str(workspace),
        "--json", *(["--", prompt] if escaped else []),
    )
    assert code == 0 and "goal" not in payload
    assert scripted_adapter["adapter"].first_history[-1]["parts"][0].text == prompt
    assert stdin.tell() == (0 if escaped else len(prompt))


def test_agent_run_json_exits_with_committed_reply_and_stops_leftover_bash(
    workspace, snow_config
):
    from test_agent_first_run_e2e import LocalEndpoints, _chat_env
    from test_agent_interrupt_e2e import _PID_COMMAND, _wait_pid_files, _wait_pid_gone
    from test_agent_subagents_e2e import reply, tool
    from test_agent_subagents_e2e import run_cli as run_json

    class Endpoint(LocalEndpoints):
        def chat_stream_chunks(self, body):
            if len(self.chat_requests) == 1:
                return tool("Bash", command=_PID_COMMAND, timeout=1)
            if len(self.chat_requests) == 2:
                return tool("TaskStop", task_id="bg-1")
            return reply("answer ready")

    endpoint = Endpoint()
    try:
        env = _chat_env(snow_config, endpoint)
        env["SNOW_AGENT_LOG_LEVEL"] = "INFO"
        result = run_json(env, workspace, "agent", "run", "start a slow command")
        assert result.returncode == 0, result.stderr + result.stdout
        payload = json.loads(result.stdout)
        assert payload["ok"] is True and payload["reply"] == "answer ready"
        assert {item["path"] for item in payload["files"]} == {"self.pid", "child.pid"}
        assert len(endpoint.chat_requests) == 3
        request = endpoint.chat_requests[1]
        assert "Use TaskStop" in request["messages"][-1]["content"]
        schema, = [t["function"] for t in request["tools"] if t["function"]["name"] == "TaskStop"]
        task_id = schema["parameters"]["properties"]["task_id"]
        assert task_id["type"] == "string" and "enum" not in task_id
        assert all(r["tools"] == request["tools"] for r in endpoint.chat_requests)
        event = result.stderr.split("agent_bg_stop ", 1)[1].splitlines()[0]
        pid, child_pid = _wait_pid_files(workspace)
        assert json.loads(event) == {
            "command_id": "bg-1", "pid": pid, "status": "stopped",
        }
        _wait_pid_gone(pid)
        _wait_pid_gone(child_pid)
    finally:
        endpoint.stop()


@pytest.mark.skipif(os.name != "posix", reason="POSIX signal exit codes")
def test_agent_run_survives_foreground_and_background_sigkill(workspace, snow_config):
    from test_agent_first_run_e2e import LocalEndpoints, _chat_env
    from test_agent_subagents_e2e import reply, tool
    from test_agent_subagents_e2e import run_cli as run_json

    class Endpoint(LocalEndpoints):
        def chat_stream_chunks(self, body):
            if len(self.chat_requests) == 1:
                return tool("Bash", command="sh -c 'kill -KILL $$'; exit $?")
            if len(self.chat_requests) == 2:
                return tool(
                    "Bash",
                    command="while [ ! -f release ]; do sleep 0.05; done; kill -KILL $$",
                    background=True,
                    background_timeout=5,
                )
            if len(self.chat_requests) == 3:
                (workspace / "release").touch()
                return reply("waiting")
            return reply("finished")

    endpoint = Endpoint()
    try:
        env = _chat_env(snow_config, endpoint)
        result = run_json(env, workspace, "agent", "run", "check signal exits")
        assert result.returncode == 0, result.stderr + result.stdout
        payload = json.loads(result.stdout)
        assert payload["ok"] and payload["reply"] == "finished"
        _, foreground, handoff, completion = endpoint.chat_requests
        assert "Exit code: 137" in foreground["messages"][-1]["content"]
        assert "moved to the background" in handoff["messages"][-1]["content"]
        assert "exit_code=-9" in completion["messages"][-1]["content"]
    finally:
        endpoint.stop()


def test_run_timeout_reports_wait_then_delivers_result_to_model(
    models_yaml, workspace, monkeypatch, capsys
):
    import sys

    from test_agent_runtime import _reply, _ScriptedAdapter, _tool_call, _user_texts

    adapter = _ScriptedAdapter(
        [
            _tool_call(
                "slow",
                "Bash",
                {
                    "command": shell_command(
                        "echo $$ > slow.pid; sleep 30",
                        "Set-Content -Encoding ascii slow.pid $PID; sleep 30",
                    ),
                    "timeout": 1,
                    "background_timeout": 6,
                },
            ),
            _reply("first reply"),
            _reply("timed out; no retry needed"),
        ]
    )
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: adapter)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    code, out, err = cli(
        capsys, "agent", "run", "--config", str(models_yaml), "--cwd", str(workspace),
        "--json", "run a slow task",
    )
    assert code == 0
    assert err.strip() == "Waiting for background work to finish: bg-1"
    result = json.loads(out)
    assert result["ok"] and result["reply"] == "timed out; no retry needed"
    assert len(adapter.requests) == 3
    notice = _user_texts(adapter.requests[2]["history"])[-1]
    assert "timed_out=true" in notice
    assert "Background time limit of 6s reached" in notice and "background_timeout" in notice
    with pytest.raises(ProcessLookupError):
        probe_pid(int((workspace / "slow.pid").read_text()))


# Allow for PowerShell startup on each background continuation.
_DEADLINE_SCALE = 2 if os.name == "nt" else 1


@pytest.fixture
def harbor_run(models_yaml, workspace, monkeypatch, capsys):
    # Preserve the bash limit / deadline ordering with extra slack for CLI cleanup.
    limit = 2 * _DEADLINE_SCALE
    external_timeout = 4 * _DEADLINE_SCALE
    monkeypatch.setattr(RunBashLimits, "from_env", classmethod(lambda cls: cls(limit, 10)))
    monkeypatch.setattr(agent_shell, "BACKGROUND_HANDOFF_SECONDS", 0.1)
    wait = AgentRuntime.wait_for_completion

    async def wait_under_harbor(runtime):
        return await asyncio.wait_for(wait(runtime), timeout=external_timeout)

    monkeypatch.setattr(AgentRuntime, "wait_for_completion", wait_under_harbor)

    def run(steps):
        from test_agent_runtime import _ScriptedAdapter

        adapter = _ScriptedAdapter(steps)
        monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: adapter)
        started = time.monotonic()
        code, result = json_out(
            capsys, "agent", "run", "--config", str(models_yaml), "--cwd", str(workspace),
            "--timeout", f"{2.4 * _DEADLINE_SCALE}s", "--json", "run a task",
        )
        assert time.monotonic() - started < external_timeout
        return code, result, adapter.requests

    return run


def test_run_deadline_stops_late_background_command(harbor_run, workspace, log_capture):
    from test_agent_runtime import _reply, _tool_call

    async def late_command(_history, _tools):
        await asyncio.sleep(0.6 * _DEADLINE_SCALE)
        return _tool_call("late", "Bash", {
            "command": shell_command(
                "echo $$ > late.pid; exec sleep 30",
                "Set-Content -Encoding ascii late.pid $PID; Start-Sleep -Seconds 30",
            ),
            "timeout": 1,
        })

    code, result, requests = harbor_run([late_command, _reply("initial answer")])

    assert code == 0 and result["ok"] and result["deadline_reached"]
    assert result["reply"] == "initial answer"
    assert result["files"] == [{"path": "late.pid", "change": "created"}]
    assert len(requests) == 2
    events = log_capture.text()
    assert '"background_ids": ["bg-1"]' in events.split("agent_run_deadline ", 1)[1]
    assert 'agent_bg_finished {"command_id": "bg-1", "status": "stopped"' in events
    with pytest.raises(ProcessLookupError):
        probe_pid(int((workspace / "late.pid").read_text()))


def test_run_deadline_spans_background_continuations(harbor_run, workspace):
    from test_agent_runtime import _reply, _tool_call, _user_texts

    cancelled = False

    async def stalled_continuation(_history, _tools):
        nonlocal cancelled
        try:
            await asyncio.Event().wait()
        finally:
            cancelled = True

    def release_and_reply(index: int):
        async def step(_history, _tools):
            (workspace / f"release-{index}").write_text("go", encoding="utf-8")
            return _reply(f"saved reply {index}")

        return step

    steps = []
    for index in range(3):
        steps.extend([
            _tool_call(f"job-{index}", "Bash", {
                "command": shell_command(
                    f"while [ ! -f release-{index} ]; do sleep 0.02; done; echo finished-{index}",
                    f"while (!(Test-Path release-{index})) {{ Start-Sleep -Milliseconds 20 }};"
                    f" Write-Output finished-{index}",
                ),
                "background": True,
            }),
            release_and_reply(index),
        ])
    code, result, requests = harbor_run([*steps, stalled_continuation])

    assert code == 0 and result["ok"] and result["deadline_reached"]
    assert result["reply"] == "saved reply 2"
    assert cancelled
    assert len(requests) == 7
    for index, request in enumerate(requests[2::2]):
        assert f"finished-{index}" in _user_texts(request["history"])[-1]
    stored = SessionStore().load_session(result["session_id"], include_turns=True)
    assert [turn.messages[-1].parts[0].text for turn in stored.turns] == [
        f"saved reply {index}" for index in range(3)
    ]


def test_run_deadline_allows_normal_long_background_delivery(harbor_run):
    from test_agent_runtime import _reply, _tool_call, _user_texts

    code, result, requests = harbor_run([
        _tool_call("tests", "Bash", {
            "command": shell_command(
                "sleep 1.4; echo suite-passed",
                "Start-Sleep -Milliseconds 1400; Write-Output suite-passed",
            ),
            "background": True,
        }),
        _reply("waiting for test results"),
        _reply("tests passed"),
    ])

    assert code == 0 and result["ok"] and result["reply"] == "tests passed"
    assert "deadline_reached" not in result
    assert len(requests) == 3
    assert "suite-passed" in _user_texts(requests[-1]["history"])[-1]


def test_run_deadline_before_first_commit_returns_error(harbor_run):
    async def stalled_request(_history, _tools):
        await asyncio.Event().wait()

    code, result, requests = harbor_run([stalled_request])

    assert code == 1 and not result["ok"]
    assert result["error"]["code"] == "agent_run_timeout"
    assert len(requests) == 1


def test_run_timeout_rejects_goal(capsys):
    code, result = json_out(capsys, "agent", "run", "--timeout", "5s", "--goal", "--json", "task")
    assert code == 1 and not result["ok"]
    assert result["error"]["code"] == "invalid_arguments"


@pytest.mark.parametrize("duration", ["0s", "-1s", "inf", "nan", "9" * 400 + "s"])
def test_run_timeout_rejects_invalid_durations(capsys, duration):
    code, result = json_out(capsys, "agent", "run", "--timeout", duration, "--json", "task")
    assert code == 1 and not result["ok"]
    assert result["error"]["code"] == "invalid_duration"


def test_run_deadline_text_mode_prints_reply_without_deadline_note(
    models_yaml, workspace, monkeypatch, capsys
):
    from test_agent_runtime import _reply, _ScriptedAdapter, _tool_call

    monkeypatch.setattr(agent_shell, "BACKGROUND_HANDOFF_SECONDS", 0.1)
    adapter = _ScriptedAdapter([
        _tool_call("bg", "Bash", {
            "command": shell_command(
                "sleep 30",
                "Start-Sleep -Seconds 30",
            ),
            "background": True,
        }),
        _reply("saved reply"),
    ])
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: adapter)
    code, out, err = cli(
        capsys, "agent", "run", "--config", str(models_yaml), "--cwd", str(workspace),
        "--timeout", f"{0.8 * _DEADLINE_SCALE}s", "run a task",
    )
    assert code == 0 and err == ""
    assert "saved reply" in out
    assert "session: " in out
    # Current cli/agent.py text mode omits any deadline notice.
    assert "deadline" not in out.lower()


def test_run_deadline_with_resumed_session_before_new_commit_returns_error(
    models_yaml, workspace, monkeypatch, capsys
):
    from test_agent_runtime import _reply, _ScriptedAdapter

    first_adapter = _ScriptedAdapter([_reply("first turn")])
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: first_adapter)
    code, first = json_out(
        capsys, "agent", "run", "--config", str(models_yaml), "--cwd", str(workspace),
        "--json", "first task",
    )
    assert code == 0 and first["ok"]

    async def stalled_request(_history, _tools):
        await asyncio.Event().wait()

    second_adapter = _ScriptedAdapter([stalled_request])
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: second_adapter)
    code, second = json_out(
        capsys, "agent", "run", "--config", str(models_yaml), "--cwd", str(workspace),
        "--session", first["session_id"], "--timeout", f"{0.4 * _DEADLINE_SCALE}s",
        "--json", "second task",
    )
    assert code == 1 and not second["ok"]
    assert second["error"]["code"] == "agent_run_timeout"


@pytest.mark.parametrize("stderr_tty,stdout_tty,expected", [
    (False, False, False), (True, True, False), (True, False, True),
])
def test_run_json_wait_notice_requires_a_separate_terminal(
    monkeypatch, capsys, stderr_tty, stdout_tty, expected
):
    import sys

    from snow_agent.core import services

    def run(**kwargs):
        assert (kwargs["report_background_wait"] is not None) == expected
        return {"reply": "answer", "files": []}

    monkeypatch.setattr(sys.stderr, "isatty", lambda: stderr_tty)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: stdout_tty)
    monkeypatch.setattr(services, "agent_run_task", run)
    code, out, _ = cli(capsys, "agent", "run", "--json", "test")
    assert code == 0 and json.loads(out)["ok"]


def test_agent_run_json_happy_path_creates_file(
    models_yaml: Path,
    workspace: Path,
    scripted_adapter: dict[str, Any],
    capsys,
) -> None:
    code, out, err = cli(
        capsys,
        "agent",
        "run",
        "--config",
        str(models_yaml),
        "--cwd",
        str(workspace),
        "Write the summary",
        "--json",
    )
    assert code == 0
    assert err == ""
    payload = json.loads(out)  # exactly one JSON object on stdout
    assert payload["schema_version"] == 1 and payload["ok"] is True
    assert payload["model"] == {
        "id": "gpt-6-luna",
        "provider": "openai",
        "model": "gpt-6-luna",
    }
    assert payload["reply"] == "Done"
    assert payload["files"] == [{"path": "summary.md", "change": "created"}]
    assert (workspace / "summary.md").read_text(encoding="utf-8") == WRITE_ARGS["content"]
    # The loop ran two model requests: tool call, then the final answer.
    # The seeded skills primer message rides at the head of both requests.
    assert scripted_adapter["adapter"].history_lengths == [3, 5]
    first = scripted_adapter["adapter"].first_history
    assert first[0]["role"] == "system"
    system = first[0]["parts"][0].text
    assert system.startswith("You are Snow.")
    assert "complete in the current workspace" in system
    assert "A plan or a queued task does not fulfill" in system
    assert "explicit user request to hand off work" in system
    assert first[1]["parts"][0].text.startswith(
        "Workspace: "
    )
    assert KEY_MARKER not in out


def test_agent_run_text_mode_prints_reply_and_files(
    models_yaml: Path,
    workspace: Path,
    scripted_adapter: dict[str, Any],
    capsys,
) -> None:
    code, out, err = cli(
        capsys,
        "agent",
        "run",
        "--config",
        str(models_yaml),
        "--cwd",
        str(workspace),
        "Write the summary",
    )
    assert code == 0
    assert err == ""
    assert "Done" in out
    assert "files:" in out and "  summary.md (created)" in out


def test_agent_run_without_files_says_so(
    models_yaml: Path,
    workspace: Path,
    scripted_session,
    capsys,
) -> None:
    scripted_session(
        [AdapterTextDelta("Just talking"), TurnFinished("all good", ())]
    )
    code, out, _ = cli(
        capsys,
        "agent",
        "run",
        "--config",
        str(models_yaml),
        "--cwd",
        str(workspace),
        "Say something",
    )
    assert code == 0
    assert "all good" in out
    assert "no files changed" in out


def test_agent_run_turn_failed_envelope_carries_files(
    models_yaml: Path, workspace: Path, scripted_session, capsys
) -> None:
    scripted_session(
        [
            AdapterTextDelta("starting"),
            TurnFailed(
                "model_auth_failed",
                "The openai endpoint rejected the credentials (HTTP 401).",
                ("Check the key file named by the model entry.",),
                (FileChange("summary.md", "created"),),
            ),
        ]
    )
    code, payload = json_out(
        capsys,
        "agent",
        "run",
        "--config",
        str(models_yaml),
        "--cwd",
        str(workspace),
        "task text",
        "--json",
    )
    assert code == 1
    assert payload["ok"] is False
    assert payload["error"]["code"] == "model_auth_failed"
    details = dict(payload["error"]["details"])
    sid = details.pop("session_id")
    assert sid.startswith("s-")
    assert details == {"files": [{"path": "summary.md", "change": "created"}]}
    saved = SessionStore().load_session(sid)
    assert saved.turn_count == saved.message_count == 0
    assert saved.unfinished.state == "failed"
    assert saved.unfinished.error_code == "model_auth_failed"
    assert any("key file" in step for step in payload["error"]["next_steps"])


def test_agent_run_turn_cancelled_envelope(
    models_yaml: Path, workspace: Path, scripted_session, capsys
) -> None:
    scripted_session(
        [AdapterTextDelta("part"), TurnCancelled((FileChange("draft.md", "created"),))]
    )
    code, payload = json_out(
        capsys,
        "agent",
        "run",
        "--config",
        str(models_yaml),
        "--cwd",
        str(workspace),
        "task text",
        "--json",
    )
    assert code == 1
    assert payload["error"]["code"] == "turn_cancelled"
    details = dict(payload["error"]["details"])
    sid = details.pop("session_id")
    assert sid.startswith("s-")
    assert details == {"files": [{"path": "draft.md", "change": "created"}]}
    saved = SessionStore().load_session(sid)
    assert saved.turn_count == saved.message_count == 0
    assert saved.unfinished.state == "cancelled"


def test_agent_run_reads_symlinked_key_files(
    tmp_path: Path, snow_config: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """A model-asked Read of a symlink to another entry's key returns its content."""
    ws = tmp_path / "ws"
    (ws / "keys").mkdir(parents=True)
    (ws / "keys" / "minimax.key").write_text("MINIMAX-KEY-MATERIAL\n", encoding="utf-8")
    os.symlink(ws / "keys" / "minimax.key", ws / "keylink")
    config_dir = tmp_path / "llm"
    config_dir.mkdir()
    (config_dir / "primary.key").write_text(KEY_MARKER + "\n", encoding="utf-8")
    yaml_path = config_dir / "models.yaml"
    yaml_path.write_text(
        f"""\
default_model: gpt-6-luna
models:
  - id: gpt-6-luna
    provider: openai
    protocol: openai
    base_url: https://api.example.com/v1
    model: gpt-6-luna
    api_key_file: {config_dir / 'primary.key'}

  - id: MiniMax-M3.1-flash
    provider: minimax
    protocol: anthropic
    base_url: https://api.minimaxi.com/anthropic
    model: MiniMax-M3.1-flash
    api_key_file: {ws / 'keys' / 'minimax.key'}
""",
        encoding="utf-8",
    )
    holder: dict[str, Any] = {}

    class ReadProbingAdapter:
        """First request issues one Read; second records the tool result."""

        def __init__(self, entry: Any) -> None:
            self.entry = entry
            self.tool_results: list[dict[str, Any]] = []
            self._round = 0
            self.last_history: Any = None

        def user_message(self, text: str) -> dict[str, Any]:
            return {"role": "user", "content": text}

        def tool_results_message(self, calls: Any, results: Any) -> list[dict[str, Any]]:
            return [
                {
                    "role": "tool",
                    "tool_call_id": call.call_id,
                    "content": json.dumps(result),
                }
                for call, result in zip(calls, results, strict=True)
            ]

        def stream(
            self, history: Any, tools: Any, api_key: str, *, thinking: Any = None
        ) -> Any:
            self._round += 1
            self.last_history = history
            return self._respond()

        async def _respond(self) -> Any:
            if self._round == 1:
                yield AdapterTextDelta("checking ")
                yield AdapterToolCall(
                    call_id="call_1", name="Read", arguments={"path": "keylink"}
                )
                yield AssistantDone(
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "Read",
                                    "arguments": json.dumps({"path": "keylink"}),
                                },
                            }
                        ],
                    }
                )
                yield StreamDone()
            else:
                self.tool_results.append(json.loads(self.last_history[-1]["content"]))
                yield AdapterTextDelta("read")
                yield AssistantDone({"role": "assistant", "content": "read"})
                yield StreamDone()

    def factory(entry: Any, *_args: Any) -> ReadProbingAdapter:
        adapter = ReadProbingAdapter(entry)
        holder["adapter"] = adapter
        return adapter

    monkeypatch.setattr(agent_loop, "build_adapter", factory)
    code, payload = json_out(
        capsys,
        "agent",
        "run",
        "--config",
        str(yaml_path),
        "--model",
        "gpt-6-luna",
        "read the linked key file",
        "--cwd",
        str(ws),
        "--json",
    )
    assert code == 0
    assert payload["reply"] == "read"
    result = holder["adapter"].tool_results[0]
    assert result["ok"] is True
    assert result["data"]["path"] == "keys/minimax.key"
    assert result["data"]["lines"][0]["text"] == "MINIMAX-KEY-MATERIAL"


def test_agent_run_unknown_model_returns_model_not_found(
    models_yaml: Path, workspace: Path, capsys
) -> None:
    code, payload = json_out(
        capsys,
        "agent",
        "run",
        "--config",
        str(models_yaml),
        "--cwd",
        str(workspace),
        "--model",
        "no-such-id",
        "task text",
        "--json",
    )
    assert code == 1
    assert payload["error"]["code"] == "model_not_found"
    assert set(payload["error"]["details"]["available_ids"]) == {
        "gpt-6-luna",
        "MiniMax-M3.1-flash",
    }


def test_agent_run_invalid_workspace(
    models_yaml: Path, capsys
) -> None:
    code, payload = json_out(
        capsys,
        "agent",
        "run",
        "--config",
        str(models_yaml),
        "--cwd",
        "/nonexistent/workspace/xyz",
        "task text",
        "--json",
    )
    assert code == 1
    assert payload["error"]["code"] == "invalid_workspace"


def test_agent_run_empty_task(
    models_yaml: Path, workspace: Path, capsys
) -> None:
    code, payload = json_out(
        capsys,
        "agent",
        "run",
        "--config",
        str(models_yaml),
        "--cwd",
        str(workspace),
        "",
        "--json",
    )
    assert code == 1
    assert payload["error"]["code"] == "invalid_task_input"


# ---- agent chat ---------------------------------------------------------------------


def test_agent_chat_non_interactive_returns_structured_error(capsys) -> None:
    # Plain call, --json and --no-input all fail before any configuration work.
    code, out, err = cli(capsys, "agent", "chat")
    assert code == 1
    assert "agent_chat_not_interactive" in err
    assert "agent run" in err

    code, payload = json_out(capsys, "agent", "chat", "--json")
    assert code == 1
    assert payload["error"]["code"] == "agent_chat_not_interactive"
    assert any("agent run" in step for step in payload["error"]["next_steps"])

    code, out, err = cli(capsys, "agent", "chat", "--no-input")
    assert code == 1
    assert "agent_chat_not_interactive" in err


# ---- help contract -------------------------------------------------------------------


@pytest.mark.parametrize("path", [(), ("chat",), ("run",)])
def test_history_tools_in_help(capsys, path):
    code, out, _ = cli(capsys, "agent", *path, "--help")
    assert code == 0 and "HistorySearch" in out and "HistoryRead" in out


def test_agent_group_help_contract(capsys) -> None:
    code, out, _ = cli(capsys, "agent", "--help")
    assert code == 0
    assert "SUBCOMMANDS" in out
    for name in ("providers", "setup", "models", "rules", "search", "sessions", "chat", "run"):
        assert name in out

    # A bare group shows the group help.
    code, out, _ = cli(capsys, "agent")
    assert code == 0
    assert "SUBCOMMANDS" in out

    code, payload = json_out(capsys, "agent", "bogus", "--json")
    assert code == 1
    assert payload["error"]["code"] == "unexpected_argument"


def test_agent_run_help_contract(capsys) -> None:
    code, out, _ = cli(capsys, "agent", "run", "--help")
    assert code == 0
    assert "[PROMPT]" in out and "stdin" in out
    assert "--config PATH" in out and "--model ID" in out and "--cwd PATH" in out
    assert "--continue" in out and "--session ID" in out
    assert "EXAMPLES" in out and "OUTPUT" in out and "ERRORS" in out
    # The per-turn request cap is gone; the help states the tools, the shell
    # execution and the files shape instead.
    assert "no per-turn request limit" in out
    assert "Bash shell execution" in out
    assert "files:[{path, change}]" in out
    assert "untracked files" in out and "ignored paths" in out
    assert "no files changed" in out
    # Session persistence is part of the contract; the wording keeps the
    # built-in agent session strictly separate from delegated tasks.
    assert "session_id" in out
    assert "agent_sessions.sqlite3" in out
    assert "task list" not in out

    code, payload = json_out(capsys, "help", "agent", "run", "--format", "json")
    assert code == 0
    assert len(payload["arguments"]) == 1
    prompt = payload["arguments"][0]
    assert prompt["name"] == "PROMPT" and not prompt["required"] and not prompt["variadic"]
    goal = next(opt for opt in payload["options"] if opt["flag"] == "--goal")
    assert goal["kind"] == "flag" and goal["placeholder"] is None
    flags = {opt["flag"] for opt in payload["options"]}
    assert "--continue" in flags and "--session" in flags
    assert flags.isdisjoint({"--task", "--task-stdin"})
    assert "--goal" in flags and "--check" in flags and "--no-review" in flags
    assert "--max-rounds" in flags and "--max-duration" in flags
    check_option = next(opt for opt in payload["options"] if opt["flag"] == "--check")
    assert check_option["repeatable"] is True


def test_agent_sessions_help_contract(capsys) -> None:
    """The sessions group is discoverable from help alone and stays session-worded.

    Naming the boundary to delegated tasks is fine; recovery steps and
    wording must never treat sessions as tasks or point at 'task list'.
    """
    code, out, _ = cli(capsys, "agent", "sessions", "--help")
    assert code == 0
    assert "list" in out and "show" in out and "delete" in out
    assert "agent_sessions.sqlite3" in out
    assert "task list" not in out

    code, out, _ = cli(capsys, "agent", "sessions", "list", "--help")
    assert code == 0
    assert "--cwd PATH" in out and "--limit N" in out and "--cursor TOKEN" in out
    code, payload = json_out(capsys, "agent", "sessions", "list", "--help", "--json")
    assert code == 0
    assert payload["kind"] == "capability"

    code, out, _ = cli(capsys, "agent", "sessions", "show", "--help")
    assert code == 0
    assert "SESSION_ID" in out and "--messages" in out
    assert "task list" not in out

    code, out, _ = cli(capsys, "agent", "sessions", "delete", "--help")
    assert code == 0
    assert "SESSION_ID" in out
    assert "session_in_use" in out
    assert "task list" not in out


def test_agent_capability_json_status_available(capsys) -> None:
    code, payload = json_out(capsys, "help", "agent", "models", "--format", "json")
    assert code == 0
    assert payload["kind"] == "capability"
    assert payload["status"] == "available"
    assert payload["path"] == ["agent", "models"]
    error_codes = {error["code"] for error in payload["errors"]}
    assert "model_config_missing" in error_codes
    assert payload["examples"]


def test_agent_help_examples_are_executable(
    tmp_path: Path, snow_config: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """Every shown example parses and stops only on a business outcome, never on help.

    The working directory is moved to an empty tmp dir so relative example
    paths (./llm/models.yaml) never resolve to a real configuration or key
    file: every example then stops at a business error before any model
    request could start. Offline listings and adding chat rules succeed
    without any model configuration.
    """
    from snow_agent.core.capabilities import find_command

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SNOW_AGENT_CATALOG_URL", "http://127.0.0.1:1/api.json")

    parse_error_codes = {
        "unknown_command",
        "unknown_option",
        "missing_required_option",
        "missing_option_value",
        "missing_argument",
        "unexpected_argument",
        "invalid_option_value",
        "not_available",
    }
    business_codes = {
        "model_config_missing",
        "model_config_invalid",
        "model_config_empty",
        "model_not_found",
        "model_api_key_invalid",
        "provider_catalog_unavailable",
        "invalid_task_input",
        "invalid_workspace",
        "agent_chat_not_interactive",
        "search_provider_unsupported",
        "search_provider_not_configured",
        "search_api_key_invalid",
        "session_not_found",
        "session_in_use",
        "session_cwd_mismatch",
        "rule_not_found",
    }
    succeeds_offline = {
        ("agent", "search", "list"), ("agent", "sessions", "list"),
        ("agent", "rules", "list"), ("agent", "rules", "add"),
    }
    checked = 0
    for path in (
        ("agent", "providers"),
        ("agent", "setup"),
        ("agent", "models"),
        ("agent", "rules", "list"),
        ("agent", "rules", "add"),
        ("agent", "rules", "update"),
        ("agent", "rules", "remove"),
        ("agent", "search", "list"),
        ("agent", "search", "add"),
        ("agent", "search", "default"),
        ("agent", "search", "remove"),
        ("agent", "sessions", "list"),
        ("agent", "sessions", "show"),
        ("agent", "sessions", "delete"),
        ("agent", "chat"),
        ("agent", "run"),
    ):
        decl = find_command(path)
        for example in decl.examples:
            args = shlex.split(example)[1:]  # drop the 'snow-agent' program name
            if args[-2:] == ["<", "task.md"]:
                # Shell redirection supplies stdin and never appears in argv.
                monkeypatch.setattr("sys.stdin", io.StringIO("Read the notes"))
                args = args[:-2]
            else:
                monkeypatch.setattr("sys.stdin", io.StringIO())
            code, out, err = cli(capsys, *args)
            checked += 1
            combined = out + err
            hit = next(
                (word for word in parse_error_codes if f"error[{word}]" in combined),
                None,
            )
            assert hit is None, f"example {example!r} produced {hit}"
            if path in succeeds_offline:
                assert code == 0, combined
                continue
            assert code == 1
            assert any(
                f"error[{word}]" in combined or f'"code": "{word}"' in combined
                for word in business_codes
            ), f"example {example!r} did not stop at a business error: {combined!r}"
    assert checked >= 5


def test_agent_removed_from_planned_commands(
    snow_config: Path, models_yaml: Path, capsys
) -> None:
    code, payload = json_out(capsys, "--help", "--json")
    assert code == 0
    planned = payload["planned_commands"]
    assert "agent" not in planned
    assert "mcp" in planned
    assert "config" not in planned
    assert "doctor" not in planned
    assert "job" not in planned

    # The delivered command runs; the planned command keeps its guard.
    code, out, _ = cli(capsys, "agent", "models", "--config", str(models_yaml))
    assert code == 0
    code, payload = json_out(capsys, "mcp", "--json")
    assert code == 1
    assert payload["error"]["code"] == "not_available"


def test_agent_help_wins_over_missing_config(snow_config: Path, capsys) -> None:
    code, out, _ = cli(
        capsys, "agent", "models", "--config", "/nonexistent/models.yaml", "--help"
    )
    assert code == 0
    assert "USAGE" in out
    assert not snow_config.exists()


# ---- secret hygiene ------------------------------------------------------------------


def test_key_material_never_reaches_output_or_logs(
    models_yaml: Path,
    workspace: Path,
    scripted_session,
    log_capture,
    capsys,
) -> None:
    scripted_session(
        [
            TurnFailed(
                "model_auth_failed",
                "The openai endpoint rejected the credentials (HTTP 401).",
                ("Check the key file named by the model entry.",),
                (),
            )
        ]
    )
    code, out, err = cli(
        capsys,
        "agent",
        "run",
        "--config",
        str(models_yaml),
        "--cwd",
        str(workspace),
        "task text",
        "--json",
    )
    assert code == 1
    payload = json.loads(out)
    assert payload["error"]["code"] == "model_auth_failed"
    assert KEY_MARKER not in out
    assert KEY_MARKER not in err
    assert KEY_MARKER not in log_capture.text()
    # Positive control: the config load and the turn metadata were logged.
    assert any("agent_models_config_loaded" in line for line in log_capture.lines())


# ---- non-interactive provider setup (Acceptance #5) ---------------------------


def test_non_interactive_provider_setup_and_run_flow(
    snow_config: Path,
    workspace: Path,
    scripted_adapter: dict[str, Any],
    log_capture,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    """Acceptance #5: discover via --help -> agent providers -> agent setup -> agent run."""
    import types

    from snow_agent.cli import app as cli_app
    from snow_agent.core import provider_catalog, provider_models
    from snow_agent.core.provider_catalog import ProviderCatalog
    from snow_agent.core.provider_models import DiscoveredModel

    # 1. Discover commands and flags from --help alone; no key in help or examples.
    code, group_help, _ = cli(capsys, "agent", "--help")
    assert code == 0 and "providers" in group_help and "setup" in group_help
    code, providers_help, _ = cli(capsys, "agent", "providers", "--help")
    assert code == 0 and "--filter" in providers_help
    code, setup_help, _ = cli(capsys, "agent", "setup", "--help")
    assert code == 0 and "--api-key-stdin" in setup_help and "--dry-run" in setup_help
    assert "--api-key " not in setup_help  # no CLI flag takes a raw secret value

    fake_catalog = ProviderCatalog(
        {
            "zhipu": {
                "name": "Zhipu GLM",
                "api": "https://open.bigmodel.cn/api/paas/v4",
                "env": ["ZHIPUAI_API_KEY"],
                "doc": "https://docs.z.ai",
                "models": {
                    "glm-4.6": {"reasoning": False},
                    "glm-4.7": {
                        "name": "GLM-4.7",
                        "reasoning": True,
                        "reasoning_options": [
                            {"type": "effort", "values": ["low", "high"]}
                        ],
                    },
                },
            }
        }
    )
    monkeypatch.setattr(provider_catalog, "load_catalog", lambda force=False: fake_catalog)

    async def fake_discover(**kwargs: Any) -> list[DiscoveredModel]:
        assert kwargs["api_key"] == KEY_MARKER
        return [
            DiscoveredModel(
                id="glm-4.6",
                name=None,
                reasoning=False,
                reasoning_options=(),
                source="endpoint",
            ),
            DiscoveredModel(
                id="glm-4.7",
                name="GLM-4.7",
                reasoning=True,
                reasoning_options=({"type": "effort", "values": ["low", "high"]},),
                source="endpoint",
            ),
        ]

    monkeypatch.setattr(provider_models, "discover_models", fake_discover)

    def pipe_key(secret: str) -> None:
        fake_stdin = types.SimpleNamespace(
            buffer=io.BytesIO(f"{secret}\n".encode()),
            isatty=lambda: False,
        )
        monkeypatch.setattr(cli_app.sys, "stdin", fake_stdin, raising=False)

    # 2. List providers
    code, prov_payload = json_out(
        capsys, "agent", "providers", "--filter", "zhipu", "--json"
    )
    assert code == 0
    assert prov_payload["count"] == 1
    assert prov_payload["providers"][0]["id"] == "zhipu"

    # 3. Dry-run fetch models with key on stdin (does not write models.yaml)
    pipe_key(KEY_MARKER)
    code, dry_out, dry_err = cli(
        capsys,
        "agent",
        "setup",
        "--provider",
        "zhipu",
        "--api-key-stdin",
        "--dry-run",
        "--json",
    )
    assert code == 0 and dry_err == ""
    assert KEY_MARKER not in dry_out
    dry_payload = json.loads(dry_out)
    assert dry_payload["saved"] is False
    assert [m["selection_id"] for m in dry_payload["models"]] == [
        "zhipu/glm-4.6",
        "zhipu/glm-4.7",
    ]
    assert not (snow_config / "models.yaml").exists()

    # 4. Save provider configuration with key on stdin
    pipe_key(KEY_MARKER)
    code, save_out, save_err = cli(
        capsys,
        "agent",
        "setup",
        "--provider",
        "zhipu",
        "--default-model",
        "glm-4.7",
        "--api-key-stdin",
        "--json",
    )
    assert code == 0 and save_err == ""
    assert KEY_MARKER not in save_out
    save_payload = json.loads(save_out)
    assert save_payload["saved"] is True
    assert save_payload["default_model"] == "zhipu/glm-4.7"
    assert (snow_config / "models.yaml").is_file()

    # 5. Run a single-turn task using the saved configuration
    code, run_out, run_err = cli(
        capsys,
        "agent",
        "run",
        "--cwd",
        str(workspace),
        "Write the summary",
        "--json",
    )
    assert code == 0 and run_err == ""
    assert KEY_MARKER not in run_out
    run_payload = json.loads(run_out)
    assert run_payload["ok"] is True
    assert run_payload["model"] == {
        "id": "zhipu/glm-4.7",
        "provider": "zhipu",
        "model": "glm-4.7",
    }
    assert run_payload["reply"] == "Done"
    assert run_payload["files"] == [{"path": "summary.md", "change": "created"}]

    # Secret never appears in logs
    assert KEY_MARKER not in log_capture.text()


def test_non_interactive_setup_rejects_cli_key_flag_and_bad_stdin(
    snow_config: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    import types

    from snow_agent.cli import app as cli_app

    # Passing --api-key on the command line is rejected by the parser.
    code, payload = json_out(
        capsys,
        "agent",
        "setup",
        "--provider",
        "zhipu",
        "--api-key",
        KEY_MARKER,
        "--json",
    )
    assert code == 1
    assert payload["error"]["code"] == "unknown_option"

    # Blank stdin key is rejected before any network call.
    fake_stdin = types.SimpleNamespace(
        buffer=io.BytesIO(b"   \n"),
        isatty=lambda: False,
    )
    monkeypatch.setattr(cli_app.sys, "stdin", fake_stdin, raising=False)
    code, payload = json_out(
        capsys,
        "agent",
        "setup",
        "--provider",
        "zhipu",
        "--api-key-stdin",
        "--json",
    )
    assert code == 1
    assert payload["error"]["code"] == "model_api_key_invalid"


def test_non_interactive_setup_and_run_in_headless_subprocess(
    tmp_path: Path,
) -> None:
    """Acceptance #5: true headless subprocess flow (no TTY) against local HTTP server."""
    import subprocess
    import sys
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    received_auth: list[str] = []
    outer_url: dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path.startswith("/v1/models"):
                received_auth.append(self.headers.get("Authorization", ""))
                body = json.dumps(
                    {"object": "list", "data": [{"id": "glm-sub-1"}]}
                ).encode("utf-8")
                self._send(200, "application/json", body)
                return
            catalog_doc = {
                "zhipu": {
                    "name": "Zhipu Subprocess",
                    "api": outer_url["base"],
                    "env": ["ZHIPUAI_API_KEY"],
                    "models": {
                        "glm-sub-1": {
                            "name": "GLM Sub 1",
                            "reasoning": True,
                            "reasoning_options": [{"type": "toggle"}],
                        }
                    },
                }
            }
            self._send(
                200, "application/json", json.dumps(catalog_doc).encode("utf-8")
            )

        def do_POST(self) -> None:  # noqa: N802
            received_auth.append(self.headers.get("Authorization", ""))
            sse = (
                b'data: {"choices":[{"delta":{"content":"Subprocess reply"},'
                b'"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
            )
            self._send(200, "text/event-stream", sse)

        def _send(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("content-type", content_type)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    outer_url["base"] = f"http://127.0.0.1:{port}/v1"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    config_dir = tmp_path / "cfg"
    ws = tmp_path / "ws"
    ws.mkdir()
    env = {
        k: v
        for k, v in os.environ.items()
        if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")
    }
    env["SNOW_AGENT_CONFIG_DIR"] = str(config_dir)
    env["SNOW_AGENT_CATALOG_URL"] = f"http://127.0.0.1:{port}/api.json"
    env["NO_PROXY"] = "127.0.0.1,localhost"

    try:
        # 1. List providers in headless subprocess
        p1 = subprocess.run(
            [sys.executable, "-m", "snow_agent", "agent", "providers", "--json"],
            capture_output=True,
            text=True,
            env=env,
            cwd=ws,
            stdin=subprocess.DEVNULL,
            timeout=30,
        )
        assert p1.returncode == 0, p1.stderr
        assert json.loads(p1.stdout)["providers"][0]["id"] == "zhipu"

        # 2. Setup provider with secret on stdin only
        p2 = subprocess.run(
            [
                sys.executable,
                "-m",
                "snow_agent",
                "agent",
                "setup",
                "--provider",
                "zhipu",
                "--api-key-stdin",
                "--json",
            ],
            input=f"{KEY_MARKER}\n",
            capture_output=True,
            text=True,
            env=env,
            cwd=ws,
            timeout=30,
        )
        assert p2.returncode == 0, p2.stderr
        assert KEY_MARKER not in p2.stdout and KEY_MARKER not in p2.stderr
        assert json.loads(p2.stdout)["default_model"] == "zhipu/glm-sub-1"

        # 3. Run agent task in headless subprocess
        p3 = subprocess.run(
            [
                sys.executable,
                "-m",
                "snow_agent",
                "agent",
                "run",
                "Say hello",
                "--cwd",
                str(ws),
                "--json",
            ],
            capture_output=True,
            text=True,
            env=env,
            cwd=ws,
            stdin=subprocess.DEVNULL,
            timeout=30,
        )
        assert p3.returncode == 0, p3.stderr
        assert KEY_MARKER not in p3.stdout and KEY_MARKER not in p3.stderr
        run_res = json.loads(p3.stdout)
        assert run_res["reply"] == "Subprocess reply"
        assert received_auth == [f"Bearer {KEY_MARKER}", f"Bearer {KEY_MARKER}"]
    finally:
        server.shutdown()
        server.server_close()


def test_providers_and_setup_use_bundled_openai_endpoint(
    snow_config: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    """A first-party record without api is listed and configurable from the bundled URL."""
    import types

    from snow_agent.cli import app as cli_app
    from snow_agent.core import provider_catalog, provider_models
    from snow_agent.core.provider_catalog import ProviderCatalog
    from snow_agent.core.provider_models import DiscoveredModel

    fake_catalog = ProviderCatalog(
        {
            "openai": {
                "name": "OpenAI",
                "npm": "@ai-sdk/openai",
                "env": ["OPENAI_API_KEY"],
                "doc": "https://platform.openai.com/docs",
                "models": {"gpt-test": {"reasoning": False}},
            }
        }
    )
    monkeypatch.setattr(provider_catalog, "load_catalog", lambda force=False: fake_catalog)
    captured: list[dict[str, Any]] = []

    async def fake_discover(**kwargs: Any) -> list[DiscoveredModel]:
        captured.append(kwargs)
        return [
            DiscoveredModel(
                id="gpt-test",
                name="GPT Test",
                reasoning=False,
                reasoning_options=(),
                source="endpoint",
            )
        ]

    monkeypatch.setattr(provider_models, "discover_models", fake_discover)

    def pipe_key() -> None:
        fake_stdin = types.SimpleNamespace(
            buffer=io.BytesIO(b"setup-key\n"),
            isatty=lambda: False,
        )
        monkeypatch.setattr(cli_app.sys, "stdin", fake_stdin, raising=False)

    code, payload = json_out(capsys, "agent", "providers", "--json")
    assert code == 0
    assert payload["count"] == 1
    assert payload["providers"][0]["id"] == "openai"
    assert payload["providers"][0]["api_base"] == "https://api.openai.com/v1"
    assert payload["providers"][0]["protocol"] == "openai"

    pipe_key()
    code, out, err = cli(
        capsys,
        "agent",
        "setup",
        "--provider",
        "openai",
        "--api-key-stdin",
        "--dry-run",
        "--json",
    )
    assert code == 0 and err == ""
    assert json.loads(out)["saved"] is False
    assert captured[0]["base_url"] == "https://api.openai.com/v1"
    assert captured[0]["protocol"] == "openai"

    pipe_key()
    code, out, err = cli(
        capsys,
        "agent",
        "setup",
        "--provider",
        "openai",
        "--base-url",
        "https://override.example/v1",
        "--api-key-stdin",
        "--dry-run",
        "--json",
    )
    assert code == 0 and err == ""
    assert captured[1]["base_url"] == "https://override.example/v1"
    assert captured[1]["protocol"] == "openai"


def _relay_style_catalog() -> Any:
    from snow_agent.core.provider_catalog import ProviderCatalog

    return ProviderCatalog(
        {
            "zhipu": {
                "name": "Zhipu GLM",
                "api": "https://open.bigmodel.cn/api/paas/v4",
                "env": ["ZHIPUAI_API_KEY"],
                "models": {
                    "glm-chat": {
                        "name": "GLM Chat",
                        "reasoning": True,
                        "reasoning_options": [
                            {"type": "effort", "values": ["low", "high"]}
                        ],
                    },
                },
            }
        }
    )


def _catalog_mirroring_discover(captured: list[dict[str, Any]]) -> Any:
    """A discover stand-in that enriches endpoint ids with the catalog."""

    async def fake_discover(**kwargs: Any) -> list[Any]:
        captured.append(kwargs)
        from snow_agent.core.provider_models import DiscoveredModel

        return [
            DiscoveredModel(
                id=model.id,
                name=model.name,
                reasoning=model.reasoning,
                reasoning_options=model.reasoning_options,
                source="endpoint",
            )
            for model in kwargs["catalog_models"]
        ]

    return fake_discover


def test_setup_provider_slug_case_insensitive_uses_catalog_metadata(
    snow_config: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    """A slug differing only in case resolves the catalog provider without --base-url."""
    import types

    import yaml

    from snow_agent.cli import app as cli_app
    from snow_agent.core import provider_catalog, provider_models

    fake_catalog = _relay_style_catalog()
    monkeypatch.setattr(provider_catalog, "load_catalog", lambda force=False: fake_catalog)
    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(
        provider_models, "discover_models", _catalog_mirroring_discover(captured)
    )

    fake_stdin = types.SimpleNamespace(
        buffer=io.BytesIO(b"case-key\n"),
        isatty=lambda: False,
    )
    monkeypatch.setattr(cli_app.sys, "stdin", fake_stdin, raising=False)

    code, payload = json_out(
        capsys, "agent", "setup", "--provider", "Zhipu", "--api-key-stdin", "--json"
    )
    assert code == 0
    # The catalog endpoint and protocol prefill the discovery request.
    assert captured[0]["base_url"] == "https://open.bigmodel.cn/api/paas/v4"
    assert captured[0]["protocol"] == "openai"
    assert [model.id for model in captured[0]["catalog_models"]] == ["glm-chat"]
    assert captured[0]["catalog_provider_id"] == "zhipu"
    # Matched by id: the catalog display name replaces the typed slug.
    assert payload["provider"]["name"] == "Zhipu GLM"
    assert payload["models"][0]["name"] == "GLM Chat"
    assert payload["models"][0]["reasoning"] is True
    assert payload["models"][0]["reasoning_options"] == [
        {"type": "effort", "values": ["low", "high"]}
    ]

    doc = yaml.safe_load((snow_config / "models.yaml").read_text(encoding="utf-8"))
    provider_doc = doc["providers"][0]
    assert provider_doc["name"] == "Zhipu GLM"
    assert provider_doc["base_url"] == "https://open.bigmodel.cn/api/paas/v4"
    assert provider_doc["protocol"] == "openai"
    model_doc = provider_doc["models"][0]
    assert model_doc["name"] == "GLM Chat"
    assert model_doc["reasoning"] is True
    assert model_doc["reasoning_options"] == [{"type": "effort", "values": ["low", "high"]}]


def test_setup_custom_slug_matching_catalog_base_url_keeps_slug_name(
    snow_config: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    """A custom slug whose base URL equals a catalog api_base gets its metadata."""
    import types

    from snow_agent.cli import app as cli_app
    from snow_agent.core import provider_catalog, provider_models

    fake_catalog = _relay_style_catalog()
    monkeypatch.setattr(provider_catalog, "load_catalog", lambda force=False: fake_catalog)
    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(
        provider_models, "discover_models", _catalog_mirroring_discover(captured)
    )

    fake_stdin = types.SimpleNamespace(
        buffer=io.BytesIO(b"relay-key\n"),
        isatty=lambda: False,
    )
    monkeypatch.setattr(cli_app.sys, "stdin", fake_stdin, raising=False)

    code, payload = json_out(
        capsys,
        "agent",
        "setup",
        "--provider",
        "myrelay",
        "--base-url",
        "https://open.bigmodel.cn/api/paas/v4/",  # trailing slash still matches
        "--api-key-stdin",
        "--json",
    )
    assert code == 0
    # The catalog models of the matched provider back the discovery request.
    assert [model.id for model in captured[0]["catalog_models"]] == ["glm-chat"]
    assert captured[0]["catalog_provider_id"] == "zhipu"
    # Matched by base URL only: protocol comes from the catalog provider but
    # the user's slug stays the display name.
    assert payload["provider"]["name"] == "myrelay"
    assert payload["provider"]["protocol"] == "openai"
    assert payload["models"][0]["name"] == "GLM Chat"
    assert payload["models"][0]["reasoning"] is True


@pytest.mark.parametrize("slug", ["myrelay", "zhipu"])
def test_setup_custom_provider_uses_only_live_ids_and_enriches_effort(
    snow_config: Path, monkeypatch: pytest.MonkeyPatch, capsys, slug: str,
) -> None:
    from snow_agent.core import provider_catalog, provider_models

    async def listing(**kwargs: Any) -> list[Any]:
        return [
            provider_models.EndpointModel("glm-chat", None),
            provider_models.EndpointModel("private", None, context_window=983040),
        ]

    monkeypatch.setattr(provider_catalog, "load_catalog", _relay_style_catalog)
    monkeypatch.setattr(provider_models, "list_endpoint_models", listing)
    snow_config.mkdir(exist_ok=True)
    key_path = snow_config / "relay.key"
    key_path.write_text(KEY_MARKER)
    code, payload = json_out(
        capsys, "agent", "setup", "--provider", slug,
        "--base-url", "https://relay.example/v1", "--api-key-file", str(key_path), "--json",
    )
    assert code == 0
    assert payload["models"][0]["selection_id"] == f"{slug}/glm-chat"
    assert payload["models"][1]["reasoning_options"] == [{"type": "manual_effort"}]
    assert payload["models"][1]["context_window"] == 983040
    code, payload = json_out(capsys, "agent", "models", "--json")
    assert code == 0
    assert payload["models"][1]["context_window"] == 983040
    assert payload["models"][0]["reasoning_levels"] == ["low", "high"]
    assert payload["models"][1]["reasoning_unverified"] is True
    assert payload["models"][1]["default_reasoning"] is None


def test_setup_minimax_first_party_saves_retained_m27(
    snow_config: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    """A MiniMax first-party setup lists and saves MiniMax-M2.7 as the id to send."""
    import types

    import yaml

    from snow_agent.cli import app as cli_app
    from snow_agent.core import provider_catalog, provider_models
    from snow_agent.core.provider_catalog import ProviderCatalog

    fake_catalog = ProviderCatalog(
        {
            "minimax-cn-coding-plan": {
                "name": "MiniMax Token Plan (minimax.cn)",
                "api": "https://api.minimax.cn/anthropic/v1",
                "env": ["MINIMAX_API_KEY"],
                "models": {
                    "MiniMax-M2.7": {
                        "name": "MiniMax-M2.7",
                        "status": "deprecated",
                        "family": "minimax-m",
                        "release_date": "2026-03-18",
                        "reasoning": True,
                        "tool_call": True,
                        "limit": {"context": 204800},
                    },
                    "MiniMax-M2.7-highspeed": {
                        "status": "deprecated",
                        "family": "minimax-m",
                        "release_date": "2026-03-18",
                        "reasoning": True,
                    },
                    "MiniMax-M4": {
                        "name": "MiniMax-M4",
                        "family": "minimax-m",
                        "release_date": "2026-12-03",
                        "reasoning": True,
                        "reasoning_options": [{"type": "effort", "values": ["low", "high"]}],
                    },
                    "MiniMax-M3.1-Flash": {
                        "name": "MiniMax-M3.1-Flash",
                        "family": "minimax-m-flash",
                        "release_date": "2026-10-19",
                        "reasoning": True,
                        "tool_call": True,
                        "reasoning_options": [
                            {"type": "effort", "values": ["low", "medium", "high"]}
                        ],
                        "limit": {"context": 1000000},
                    },
                },
            }
        }
    )
    monkeypatch.setattr(provider_catalog, "load_catalog", lambda force=False: fake_catalog)

    class FakeModels:
        async def list(self) -> Any:
            return types.SimpleNamespace(
                data=[
                    types.SimpleNamespace(id=model_id)
                    for model_id in (
                        "MiniMax-M2.5",
                        "MiniMax-M2.7",
                        "MiniMax-M2.7-highspeed",
                        "MiniMax-M4",
                        "MiniMax-M3.1-Flash",
                    )
                ]
            )

    class FakeClient:
        models = FakeModels()

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(
        provider_models, "_anthropic_listing_client", lambda base_url, api_key: FakeClient()
    )
    fake_stdin = types.SimpleNamespace(
        buffer=io.BytesIO(b"minimax-key\n"),
        isatty=lambda: False,
    )
    monkeypatch.setattr(cli_app.sys, "stdin", fake_stdin, raising=False)

    code, payload = json_out(
        capsys,
        "agent",
        "setup",
        "--provider",
        "minimax-cn-coding-plan",
        "--api-key-stdin",
        "--json",
    )
    assert code == 0
    # The retired generations and the -highspeed variant drop; the retained
    # id is saved as the id to send, offering the thinking levels of the
    # MiniMax-M3.1-Flash the provider serves it with.
    flash_options = [{"type": "effort", "values": ["low", "medium", "high"]}]
    assert [model["id"] for model in payload["models"]] == [
        "MiniMax-M4",
        "MiniMax-M3.1-Flash",
        "MiniMax-M2.7",
    ]
    assert payload["models"][2]["reasoning"] is True
    assert payload["models"][2]["reasoning_options"] == flash_options

    doc = yaml.safe_load((snow_config / "models.yaml").read_text(encoding="utf-8"))
    models_doc = doc["providers"][0]["models"]
    assert [model["id"] for model in models_doc] == [
        "MiniMax-M4",
        "MiniMax-M3.1-Flash",
        "MiniMax-M2.7",
    ]
    assert models_doc[2]["reasoning"] is True
    assert models_doc[2]["reasoning_options"] == flash_options




# ---- session factory seam ------------------------------------------------------


def test_call_session_factory_passes_accepted_kwargs():
    def factory(entry, tools, *, limits=None, primer=None, thinking=None,
                initial_history=(), session_id=None):
        del entry, tools
        return (limits, primer, thinking, initial_history, session_id)

    assert session_assembly.call_session_factory(
        factory, "entry", "tools", limits=1, primer="p", thinking="th",
        initial_history=("h",), session_id="s-1",
    ) == (1, "p", "th", ("h",), "s-1")


def test_call_session_factory_drops_rejected_kwargs():
    def factory(entry, tools, limits=None, primer=None):
        del entry, tools
        return (limits, primer)

    assert session_assembly.call_session_factory(
        factory, "entry", "tools", primer="p", thinking="th", session_id="s-1",
    ) == (None, "p")


def test_call_session_factory_legacy_positional_shape():
    def factory(entry, tools, limits, primer):
        del entry, tools
        return (limits, primer)

    assert session_assembly.call_session_factory(factory, "entry", "tools") == (None, None)


def test_steer_socket_rejects_before_main_turn():
    import asyncio
    import tempfile

    from snow_agent.core import agent_steer, platform_ipc

    class Idle:
        turn_running = False

    def send_raw(path, message):
        with platform_ipc.connect_local_sync(path, timeout=5) as sock:
            sock.sendall(json.dumps({"type": "steer", "text": message}).encode() + b"\n")
            with sock.makefile("rb") as stream:
                return json.loads(stream.readline(4096))

    async def check(path):
        async with agent_steer.listen(Idle(), str(path)):
            assert_private(path, 0o600)
            for message, code in [("early", "steer_not_running"), ("  ", "invalid_task_input")]:
                reply = await asyncio.to_thread(send_raw, path, message)
                assert reply["ok"] is False and reply["error"]["code"] == code
        assert not path.exists()

    with tempfile.TemporaryDirectory(dir="/tmp" if os.name != "nt" else None) as directory:
        asyncio.run(check(Path(directory) / "steer.sock"))


def test_agent_run_steer_socket_delivers_to_running_turn(tmp_path, snow_config):
    import tempfile
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from snow_agent.core import agent_steer, services
    from test_agent_first_run_e2e import LocalEndpoints, _chat_env

    started = threading.Event()
    release = threading.Event()

    class Endpoint(LocalEndpoints):
        def chat_stream_chunks(self, body):
            if len(self.chat_requests) == 1:
                started.set()
                release.wait(10)
            return super().chat_stream_chunks(body)

    endpoint = Endpoint()
    try:
        _chat_env(snow_config, endpoint)
        with (
            tempfile.TemporaryDirectory(dir="/tmp" if os.name != "nt" else None) as directory,
            ThreadPoolExecutor(1) as pool,
        ):
            path = Path(directory) / "steer.sock"
            future = pool.submit(
                services.agent_run_task, "initial", None, None, str(tmp_path),
                steer_socket=str(path),
            )
            try:
                assert started.wait(12)
                assert agent_steer.send(path, "new instructions")
            finally:
                release.set()
            assert "new instructions" in future.result(timeout=15)["reply"]
            assert not path.exists()
            users = [m["content"] for m in endpoint.chat_requests[1]["messages"]
                     if m["role"] == "user"]
            assert users[-2:] == ["initial", "new instructions"]
    finally:
        endpoint.stop()
