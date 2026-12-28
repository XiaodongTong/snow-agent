"""Interrupted root turns must be inspectable without becoming resumable."""

import asyncio
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from snow_agent.core import agent_loop
from snow_agent.core.agent_events import ToolCallFinished
from snow_agent.core.agent_runtime import AgentRuntime, RuntimeSpec, TurnEventObserved
from snow_agent.core.agent_session_store import SessionStore
from snow_agent.core.errors import SnowError
from snow_agent.core.model_messages import (
    AssistantDone,
    NeutralMessage,
    StreamDone,
    TextPart,
    TokenUsage,
    ToolCall,
    ToolCallPart,
)

KEY = "fake-test-credential-384912"


class Adapter:
    def __init__(self, mode):
        self.mode = mode
        self.entered = asyncio.Event()
        self.requests = 0

    async def stream(self, history, tools, api_key, **kwargs):
        self.requests += 1
        if self.mode == "batch":
            parts = []
            for i, command in enumerate(("echo first > output; echo ready", "echo last > later")):
                args = {"command": command}
                yield ToolCall(str(i), "Bash", args)
                parts.append(ToolCallPart(str(i), "Bash", args, json.dumps(args)))
            yield AssistantDone(NeutralMessage("assistant", tuple(parts)))
            yield StreamDone(stop_reason="tool_use")
            return
        if self.requests <= 2:
            i = self.requests
            args = {"file_path": "example.txt"}
            call = ToolCall(f"id{i}", "Read", args)
            yield call
            part = ToolCallPart(call.call_id, call.name, args, json.dumps(args))
            yield AssistantDone(NeutralMessage("assistant", (part,)))
            yield StreamDone(
                usage=TokenUsage(input_tokens=10 * i, output_tokens=i, provider_reported=True),
                stop_reason="tool_use",
            )
            return
        if self.mode == "kill":
            if os.name == "nt":
                os._exit(9)
            os.kill(os.getpid(), signal.SIGKILL)
        if self.mode == "cancel":
            self.entered.set()
            await asyncio.Event().wait()
        if self.mode == "fail":
            raise SnowError("model_stream_interrupted", "offline stream interrupted")
        yield AssistantDone(NeutralMessage("assistant", (TextPart("done"),)))
        yield StreamDone(stop_reason="end_turn")


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(tmp_path / "config"))
    (tmp_path / "key").write_text(KEY)
    (tmp_path / "example.txt").write_text(f"evidence {KEY}\nsecond line\n")
    (tmp_path / "models.yaml").write_text(
        json.dumps(
            {
                "default_model": "test",
                "models": [
                    {
                        "id": "test",
                        "provider": "openai",
                        "protocol": "openai",
                        "base_url": "https://example.invalid/v1",
                        "model": "test",
                        "api_key_file": "key",
                    }
                ],
            }
        )
    )
    return tmp_path


async def _run(root, mode, sid=None):
    adapter = Adapter(mode)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(agent_loop, "build_adapter", lambda *a, **kw: adapter)
        runtime = AgentRuntime.open(
            RuntimeSpec(
                cwd=root,
                config_path=root / "models.yaml",
                session_id=sid,
            )
        )
        try:
            if mode == "batch":

                def stop_after_one(event):
                    if isinstance(event, TurnEventObserved) and isinstance(
                        event.event, ToolCallFinished
                    ):
                        runtime.stop()

                runtime.subscribe(stop_after_one)
            runtime.submit(f"inspect {mode} {KEY}")
            if mode == "cancel":
                await asyncio.wait_for(adapter.entered.wait(), 5)
                runtime.stop()
            return await asyncio.wait_for(runtime.wait_for_completion(), 10)
        finally:
            await runtime.close()


def _partial(root):
    (path,) = (root / "config/sessions").glob("partial-*.jsonl")
    from _platform_checks import assert_private

    assert_private(path, 0o600)
    raw = path.read_text()
    assert KEY not in raw
    rows = [json.loads(line) for line in raw.splitlines()]
    assert rows[0]["incomplete"] is True
    responses = [r for r in rows if r["event"] == "response"]
    assert [
        (r["request_no"], r["usage"]["input_tokens"], r["usage"]["output_tokens"], r["stop_reason"])
        for r in responses
    ] == [(1, 10, 1, "tool_use"), (2, 20, 2, "tool_use")]
    messages = [r for r in rows if r["event"] == "message"]
    assert [m["role"] for m in messages] == ["user", "assistant", "tool", "assistant", "tool"]
    for i in (1, 2):
        call = messages[2 * i - 1]["parts"][0]
        result = messages[2 * i]["parts"][0]
        assert call["arguments"] == {"file_path": "example.txt"}
        assert call["call_id"] == result["call_id"] == f"id{i}"
        assert json.loads(result["content"])["ok"] is True
        assert "evidence [redacted]" in result["content"] and "second line" in result["content"]
    return path, rows


@pytest.mark.parametrize("resume", [False, True])
def test_sigkill_during_request_and_subsequent_commit(workspace, resume):
    sid = asyncio.run(_run(workspace, "first")).session_id if resume else None
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "from tests.test_agent_turn_journal import _run; import asyncio, pathlib, sys; "
            "asyncio.run(_run(pathlib.Path(sys.argv[1]), 'kill', sys.argv[2] or None))",
            str(workspace),
            sid or "",
        ],
        timeout=20,
        capture_output=True,
        cwd=Path(__file__).resolve().parents[1],
    )
    assert proc.returncode == (9 if os.name == "nt" else -signal.SIGKILL), proc.stderr
    path, rows = _partial(workspace)
    assert rows[-1]["event"] == "request" and rows[-1]["request_no"] == 3
    assert rows[0]["turn_no"] == 1 + int(resume)
    store = SessionStore()
    if not resume:
        assert store.get_session_meta(rows[0]["session_id"]) is None
        return
    assert rows[0]["session_id"] == sid
    before = path.read_bytes()
    assert store.load_session(sid).turn_count == 1
    assert asyncio.run(_run(workspace, "retry", sid)).ok
    loaded = store.load_session(sid)
    assert loaded.turn_count == 2
    assert [m.role for m in loaded.messages] == [
        "user",
        "assistant",
        "tool",
        "assistant",
        "tool",
        "assistant",
    ] * 2
    assert "inspect kill" not in (path.parent / f"{sid}.jsonl").read_text()
    assert list(path.parent.glob("partial-*.jsonl")) == [path]
    assert path.read_bytes() == before
    store.delete_session(sid)
    assert not path.exists()


@pytest.mark.parametrize(
    "mode,code,outcome",
    [
        ("fail", "model_stream_interrupted", "failed"),
        ("cancel", "turn_cancelled", "cancelled"),
    ],
)
def test_rollback_keeps_attempt_and_error_usage(workspace, mode, code, outcome, monkeypatch):
    monkeypatch.setattr("snow_agent.core.agent_transport_retry.RETRY_DELAYS_S", ())
    run = asyncio.run(_run(workspace, mode))
    assert not run.ok and run.error.code == code
    usage = run.error.details["usage"]
    assert (usage["input_tokens"], usage["output_tokens"]) == (30, 3)
    _, rows = _partial(workspace)
    assert rows[-1]["event"] == "stop" and rows[-1]["outcome"] == outcome
    assert SessionStore().get_session_meta(rows[0]["session_id"]) is None


def test_interrupted_batch_keeps_result_and_omits_journal_from_file_changes(workspace):
    run = asyncio.run(_run(workspace, "batch"))
    assert run.error.code == "turn_cancelled"
    assert list(run.files) == [{"path": "output", "change": "created"}]
    assert not (workspace / "later").exists()
    (path,) = (workspace / "config/sessions").glob("partial-*.jsonl")
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    (assistant,) = [r for r in rows if r.get("role") == "assistant"]
    assert [p["call_id"] for p in assistant["parts"]] == ["0", "1"]
    (result,) = [r for r in rows if r.get("role") == "tool"]
    assert result["call_index"] == 0
    assert json.loads(result["parts"][0]["content"])["data"]["stdout"] == "ready\n"


def test_failed_commit_retains_final_message(workspace, monkeypatch):
    def fail_commit(*args, **kwargs):
        raise SnowError("session_persist_failed", "injected failure")

    monkeypatch.setattr(SessionStore, "commit_turn", fail_commit)
    run = asyncio.run(_run(workspace, "finish"))
    assert run.persist_error.code == "session_persist_failed"
    (path,) = (workspace / "config/sessions").glob("partial-*.jsonl")
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert rows[-1]["role"] == "assistant" and rows[-1]["parts"][0]["text"] == "done"
    assert rows[-2]["stop_reason"] == "end_turn"
