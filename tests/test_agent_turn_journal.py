"""Redacted turn diagnostics and independently resumable session checkpoints."""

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
from snow_agent.core.agent_evidence import EvidencePolicy
from snow_agent.core.agent_runtime import AgentRuntime, RuntimeSpec, TurnEventObserved
from snow_agent.core.agent_session_store import SessionStore
from snow_agent.core.agent_sessions import agent_sessions_show
from snow_agent.core.agent_shell import MAX_BASH_COMMAND_CHARS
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
# Plain text the credential word list would otherwise cut at ``token``.
PIPE = (
    '"""Pipeline stages.\n'
    "\n"
    "    passes are executed.  Rank 0 owns the input token embedding; the last rank\n"
    "    owns the final norm.\n"
    '"""\n'
    "token = tokenizer.decode(ids)\n"
    'headers = {"token": "abc"}\n'
)
OLD = "token = tokenizer.decode(ids)\n"
NEW = "token = tokenizer.decode(ids, skip_special_tokens=True)\n"
CREDENTIAL_OUTPUT = "clone https://git:hunter2@example.invalid/repo sk-abcdefghijklmnopqw\n"
LONG_COMMAND = (
    "cat > x.go <<'EOF'\n\tv := string(kv.Key)\n" + "x" * MAX_BASH_COMMAND_CHARS + "\nEOF"
)
WRITE_STEPS = (
    ("Write", {"file_path": "pipeline.py", "content": PIPE}),
    ("Edit", {"file_path": "pipeline.py", "old_string": OLD, "new_string": NEW}),
    ("Read", {"file_path": "pipeline.py"}),
    ("Bash", {"command": f"echo '{CREDENTIAL_OUTPUT.rstrip()}'"}),
    ("Bash", {"command": LONG_COMMAND}),
    ("Read", {"file_path": ".env"}),
    ("Read", {"file_path": "missing.pem"}),
)


class Adapter:
    def __init__(self, mode):
        self.mode = mode
        self.entered = asyncio.Event()
        self.requests = 0

    async def stream(self, history, tools, api_key, **kwargs):
        self.requests += 1
        if self.mode == "batch":
            parts = []
            commands = (
                "echo first > output; echo ready",
                f"{sys.executable} -c \"import time; time.sleep(30)\" && echo last > later",
            )
            for i, command in enumerate(commands):
                args = {"command": command}
                yield ToolCall(str(i), "Bash", args)
                parts.append(ToolCallPart(str(i), "Bash", args, json.dumps(args)))
            yield AssistantDone(NeutralMessage("assistant", tuple(parts)))
            yield StreamDone(stop_reason="tool_use")
            return
        if self.mode == "write":
            if self.requests > len(WRITE_STEPS):
                raise SnowError("model_stream_interrupted", "offline stream interrupted")
            name, args = WRITE_STEPS[self.requests - 1]
            call = ToolCall(f"id{self.requests}", name, args)
            yield call
            part = ToolCallPart(call.call_id, name, args, json.dumps(args))
            yield AssistantDone(NeutralMessage("assistant", (part,)))
            yield StreamDone(stop_reason="tool_use")
            return
        if self.mode == "retry":
            assert self.requests == 1
            assert history[-1].display_text().startswith("inspect retry")
            tools = [m for m in history if m.role == "tool"]
            assert [m.parts[0].call_id for m in tools[-2:]] == ["id1", "id2"]
            assert all(KEY in m.parts[0].content for m in tools[-2:])
        elif self.requests <= 2:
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
    if resume:
        assert rows[0]["session_id"] == sid
    sid = rows[0]["session_id"]
    before = path.read_bytes()
    original = store.load_session(sid)
    assert original.turn_count == int(resume)
    saved = original.unfinished.request
    assert saved.user_text == f"inspect kill {KEY}"
    assert [m.role for m in saved.messages] == ["user", "assistant", "tool", "assistant", "tool"]
    show = agent_sessions_show(sid, include_messages=True)
    assert show["unfinished"]["state"] == "interrupted"
    assert show["unfinished"]["tool_call_count"] == 2
    assert len(show["messages"]) == len(original.messages)
    assert asyncio.run(_run(workspace, "retry", sid)).ok
    loaded = store.load_session(sid)
    assert loaded.turn_count == 1 + int(resume)
    assert loaded.unfinished is None
    assert loaded.messages[:-2] == (*original.messages, *saved.messages)
    assert loaded.messages[-2].display_text() == f"inspect retry {KEY}"
    assert loaded.messages[-1].display_text() == "done"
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
    saved = SessionStore().load_session(rows[0]["session_id"])
    assert saved.turn_count == 0 and not saved.messages
    assert saved.unfinished.state == outcome
    assert saved.unfinished.public()["tool_call_count"] == 2
    if mode == "fail":
        assert saved.unfinished.error_code == code


def test_journal_keeps_tool_arguments_and_results_verbatim(workspace, monkeypatch):
    monkeypatch.setattr("snow_agent.core.agent_transport_retry.RETRY_DELAYS_S", ())
    (workspace / ".env").write_text("private file contents")
    run = asyncio.run(_run(workspace, "write"))
    assert run.error.code == "model_stream_interrupted"
    (path,) = (workspace / "config/sessions").glob("partial-*.jsonl")
    raw = path.read_text()
    assert KEY not in raw and "private file contents" not in raw and "missing.pem" not in raw
    rows = [json.loads(line) for line in raw.splitlines()]
    messages = [r for r in rows if r["event"] == "message"]
    assert [m["role"] for m in messages] == ["user"] + ["assistant", "tool"] * len(WRITE_STEPS)
    calls = [m["parts"][0] for m in messages[1::2]]
    results = []
    for call, message in zip(calls, messages[2::2], strict=True):
        result = message["parts"][0]
        assert call["call_id"] == result["call_id"]
        assert call["name"] == result["name"]
        results.append(json.loads(result["content"]))
    edited = PIPE.replace(OLD, NEW)
    assert [c["name"] for c in calls] == [name for name, _ in WRITE_STEPS]
    assert calls[0]["arguments"] == {"file_path": "pipeline.py", "content": PIPE}
    assert results[0]["data"]["bytes"] == len(PIPE)
    assert calls[1]["arguments"] == {
        "file_path": "pipeline.py",
        "old_string": OLD,
        "new_string": NEW,
    }
    assert results[1]["data"]["bytes"] == len(edited)
    assert [line["text"] for line in results[2]["data"]["lines"]] == edited.splitlines()
    assert calls[2]["arguments"] == {"file_path": "pipeline.py"}
    # Known credential prefixes and the key stay masked.
    assert results[3]["data"]["stdout"] == (
        "clone https://[redacted]example.invalid/repo [redacted]\n"
    )
    assert calls[4]["arguments"] == {"command": LONG_COMMAND}
    assert results[4] == {
        "ok": False,
        "error": {
            "code": "invalid_params",
            "message": f"Parameter 'command' must be at most {MAX_BASH_COMMAND_CHARS} characters.",
        },
    }
    assert all(c["arguments"] == {"redacted": True} for c in calls[5:])
    assert results[5] == {"redacted": True, "ok": True}
    assert results[6] == {"redacted": True, "ok": False, "error": {"code": "not_found"}}


def test_journal_policy_masks_only_key_and_known_prefixes():
    policy = EvidencePolicy(KEY, word_list=False)
    for line in (
        "    passes are executed.  Rank 0 owns the input token embedding; the last rank",
        "token = tokenizer.decode(ids)",
        "input_token = ids[0]",
        'headers = {"token": "abc"}',
        "The token is padded to 8.",
        "tokens = tokenizer(x)",
        "max_tokens=32768",
    ):
        assert policy.redact(line) == line
    assert policy.redact_data({"token": "abc"}) == {"token": "abc"}
    assert policy.redact(f"api_key: {KEY} sk-abcdefghijklmnop") == "api_key: [redacted] [redacted]"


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
    delta = SessionStore().load_session(rows[0]["session_id"]).unfinished.request
    assert [m.role for m in delta.messages] == ["user", "assistant", "tool"]
    assert [part.call_id for part in delta.messages[1].parts] == ["0"]
    assert delta.messages[2].parts[0].call_id == "0"
    assert delta.files[0].path == "output"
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
    session = SessionStore().load_session(rows[0]["session_id"])
    assert not session.messages
    assert session.unfinished.request.messages[-1].display_text() == "done"


def test_retry_after_commit_and_final_state_write_fail_on_same_host(workspace, monkeypatch):
    adapter = Adapter("finish")
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *args, **kwargs: adapter)

    async def drive():
        spec = RuntimeSpec(cwd=workspace, config_path=workspace / "models.yaml")
        runtime = AgentRuntime.open(spec)
        try:
            with monkeypatch.context() as disk:
                def fail(*args, **kwargs):
                    disk.setattr(SessionStore, "save_unfinished_turn", fail)
                    raise SnowError("session_persist_failed", "disk full")

                disk.setattr(SessionStore, "commit_turn", fail)
                runtime.submit("initial")
                outcome = await runtime.wait_for_completion()
                assert outcome.persist_error.code == "session_persist_failed"
                saved = runtime.pending_request
                assert saved.messages[-1].display_text() == "done"
            runtime.submit("confirm results")
            assert (await runtime.wait_for_completion()).ok
            stored = SessionStore().load_session(runtime.session_id)
            assert stored.turn_count == 1 and stored.unfinished is None
            assert stored.messages[:-2] == saved.messages
            assert stored.messages[-2].display_text() == "confirm results"
            assert adapter.requests == 4
        finally:
            await runtime.close()

    asyncio.run(asyncio.wait_for(drive(), 10))
