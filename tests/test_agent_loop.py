"""Offline tests for the built-in agent loop and its model adapters.

Loop tests run :class:`AgentSession` against a scripted fake adapter, so no
network call happens. OpenAI adapter tests drive the real adapter through
the :func:`snow_agent.core.model_openai._openai_sdk_client` seam;
Anthropic adapter tests patch
:func:`snow_agent.core.model_anthropic._anthropic_sdk_client`. Both seams
receive an official SDK client backed by an ``httpx2.AsyncClient`` on a
``MockTransport`` that records every request and serves canned SSE byte
streams or non-2xx responses. Async code is driven with ``asyncio.run``
because the project tests run on plain pytest without an asyncio plugin.
"""

from __future__ import annotations

import asyncio
import copy
import json
import re
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx2
import pytest

from _platform_checks import powershell_child, probe_pid, shell_command
from snow_agent.core import (
    agent_loop,
    agent_recovery,
    agent_transport_retry,
    agent_workspace_changes,
    model_adapter,
    model_anthropic,
    model_openai,
    model_thinking,
    model_transport,
    web_fetch,
)
from snow_agent.core.agent_capability_tools import AgentTools
from snow_agent.core.agent_loop import (
    AgentSession,
    LoopLimits,
    ModelRecoveryWait,
    SteerInjected,
    TextDelta,
    ToolCallFinished,
    ToolCallStarted,
    TransportRetry,
    TurnCancelled,
    TurnFailed,
    TurnFinished,
    UsageUpdated,
)
from snow_agent.core.agent_loop import (
    ThinkingDelta as LoopThinkingDelta,
)
from snow_agent.core.agent_models import (
    ModelEntry,
    ThinkingChoice,
    load_models_config,
    thinking_choices,
)
from snow_agent.core.agent_recovery import PendingRequest, Recovery
from snow_agent.core.agent_session_codec import new_session_id
from snow_agent.core.agent_session_store import SessionStore
from snow_agent.core.agent_tool_results import PAGED_TOOLS, serialized_bytes
from snow_agent.core.agent_tool_text import tool_result_text
from snow_agent.core.agent_tools import FileChange, WorkspaceTools
from snow_agent.core.errors import SnowError
from snow_agent.core.model_adapter import (
    ANTHROPIC_MAX_TOKENS,
    AssistantDone,
    NeutralMessage,
    RedactedThinkingPart,
    StreamDone,
    TextPart,
    ThinkingPart,
    ToolCallInvalid,
    ToolCallPart,
    ToolResultPart,
    _anthropic_base_url,
    neutral_user_message,
)
from snow_agent.core.model_adapter import (
    TextDelta as AdapterTextDelta,
)
from snow_agent.core.model_adapter import (
    ThinkingDelta as AdapterThinkingDelta,
)
from snow_agent.core.model_adapter import (
    ToolCall as AdapterToolCall,
)
from snow_agent.core.model_limits import LimitSignal
from snow_agent.core.model_transport import ModelLimitError
from snow_agent.core.web_http import WebResponse

OPENAI_ENTRY = ModelEntry(
    id="gpt-6-luna",
    provider="openai",
    protocol="openai",
    base_url="https://api.example.com/v1",
    model="gpt-6-luna",
    api_key_path=Path("/cfg/k.env"),
)

ANTHROPIC_ENTRY = ModelEntry(
    id="MiniMax-M3.1-flash",
    provider="minimax",
    protocol="anthropic",
    base_url="https://api.minimaxi.com/anthropic",
    model="MiniMax-M3.1-flash",
    api_key_path=Path("/cfg/m.env"),
)


# ---- shared helpers -------------------------------------------------------------


async def _async_chunks(chunks: list[bytes]) -> AsyncIterator[bytes]:
    """Serve canned byte chunks as an async stream.

    An ``httpx.AsyncClient`` only iterates responses backed by an async byte
    stream, so scripted 200 responses are wrapped in an async generator.
    """
    for chunk in chunks:
        yield chunk


class FakeAnthropicHttp:
    """Scripted httpx2 transport for the OpenAI and Anthropic SDK adapters.

    Install over the ``_anthropic_sdk_client`` or ``_openai_sdk_client``
    seam, then append one script item per request: a list of byte chunks
    serves one streamed 200 response, a ``(status, body_bytes)`` tuple
    serves a non-2xx response, and a ``BaseException`` raises from the
    transport (connect/timeout simulation). Every request is recorded for
    assertions.
    """

    def __init__(self) -> None:
        self.requests: list[Any] = []
        self.responses: list[Any] = []
        self.closed = False
        self._response_cls = httpx2.Response

    def install(
        self,
        monkeypatch: pytest.MonkeyPatch,
        seam: str = "_anthropic_sdk_client",
    ) -> FakeAnthropicHttp:
        sdk_transport = httpx2.MockTransport(self)

        if seam == "_openai_sdk_client":
            from openai import AsyncOpenAI

            def openai_factory(base_url: str, api_key: str) -> Any:
                http = httpx2.AsyncClient(transport=sdk_transport)
                original = http.aclose

                async def aclose() -> None:
                    self.closed = True
                    await original()

                http.aclose = aclose  # type: ignore[method-assign]
                return AsyncOpenAI(
                    base_url=base_url, api_key=api_key, http_client=http, max_retries=0
                )

            monkeypatch.setattr(model_openai, seam, openai_factory)
            return self

        from anthropic import AsyncAnthropic

        def anthropic_factory(base_url: str, api_key: str) -> Any:
            http = httpx2.AsyncClient(transport=sdk_transport)
            original = http.aclose

            async def aclose() -> None:
                self.closed = True
                await original()

            http.aclose = aclose  # type: ignore[method-assign]
            return AsyncAnthropic(
                base_url=_anthropic_base_url(base_url),
                api_key=api_key,
                http_client=http,
                max_retries=0,
            )

        monkeypatch.setattr(model_anthropic, seam, anthropic_factory)
        return self

    def __call__(self, request: Any) -> Any:
        self.requests.append(request)
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, tuple):
            status, body = item
            return self._response_cls(
                status,
                headers={"content-type": "application/json"},
                content=body,
            )
        return self._response_cls(
            200,
            headers={"content-type": "text/event-stream"},
            content=_async_chunks(item),
        )


def _assistant(text: str | None = None, tool_calls: list[dict] | None = None) -> dict:
    """OpenAI-style assistant message."""
    return {"role": "assistant", "content": text, "tool_calls": tool_calls}


def _assistant_message_for(call: AdapterToolCall) -> dict:
    """OpenAI-style assistant message echoing one tool call verbatim."""
    return {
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


def _assistant_message_for_many(calls: list[AdapterToolCall]) -> dict:
    """OpenAI-style assistant message echoing several tool calls verbatim."""
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": call.call_id,
                "type": "function",
                "function": {"name": call.name, "arguments": json.dumps(call.arguments)},
            }
            for call in calls
        ],
    }


def _tool_request(call: AdapterToolCall, *more: AdapterToolCall) -> list[Any]:
    """One scripted request: complete tool calls plus their assistant message."""
    calls = [call, *more]
    return list(calls) + [AssistantDone(_assistant_message_for_many(calls))]


def _final(text: str) -> list[Any]:
    """One scripted request that answers with final text."""
    return [AdapterTextDelta(text), AssistantDone(_assistant(text=text)), StreamDone()]


class FakeAdapter:
    """Scripted adapter matching the ModelAdapter surface for loop tests."""

    def __init__(self, script: list[Any]) -> None:
        self.script = list(script)
        self.requests: list[dict[str, Any]] = []
        self.closed_streams = 0

    async def stream(
        self,
        history: list[dict],
        tools: list[dict],
        api_key: str,
        *,
        thinking: Any = None,
    ) -> Any:
        self.requests.append(
            {
                "history": [dict(message) for message in history],
                "tools": [dict(tool) for tool in tools],
                "api_key": api_key,
                "thinking": thinking,
            }
        )
        try:
            item = self.script.pop(0) if self.script else []
            if isinstance(item, BaseException):
                raise item
            if callable(item):
                gen = item()
                try:
                    async for event in gen:
                        yield event
                finally:
                    await gen.aclose()
                return
            for event in item:
                yield event
        finally:
            self.closed_streams += 1

    def user_message(self, text: str) -> dict[str, Any]:
        return {"role": "user", "content": text}

    def tool_results_message(
        self, calls: list[Any], results: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        return [
            {
                "role": "tool",
                "tool_call_id": call.call_id,
                "content": json.dumps(result),
            }
            for call, result in zip(calls, results, strict=True)
        ]


def _make_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    script: list[Any],
    *,
    entry: ModelEntry | None = None,
    limits: LoopLimits | None = None,
) -> tuple[AgentSession, FakeAdapter, WorkspaceTools]:
    entry = entry if entry is not None else OPENAI_ENTRY
    fake = FakeAdapter(script)
    monkeypatch.setattr(agent_loop, "build_adapter", lambda _entry, *_args: fake)
    tools = WorkspaceTools(tmp_path)
    session = AgentSession(entry, tools, limits=limits)
    return session, fake, tools


def _collect(session: AgentSession, task: str = "task", key: str = "key-1") -> list:
    """Collect a turn's events, minus the display-only UsageUpdated stream.

    Usage events arrive once per sub-request (see ``test_agent_usage.py``);
    these loop tests index into event positions, so they are dropped here.
    """
    return _collect_visible(session.run_turn(task, key))


def _collect_visible(aiter: Any) -> list:
    async def drive() -> list:
        events = []
        async for event in aiter:
            if isinstance(event, UsageUpdated):
                continue
            events.append(event)
        return events

    return asyncio.run(drive())


def _sse(payload: dict[str, Any]) -> bytes:
    """One native Anthropic SSE frame."""
    return f"event: {payload['type']}\ndata: {json.dumps(payload)}\n\n".encode()


def _glob_call(call_id: str, pattern: str = "notes/*.md") -> AdapterToolCall:
    return AdapterToolCall(call_id=call_id, name="Glob", arguments={"pattern": pattern})


# ---- loop tests -------------------------------------------------------------------


def test_text_streaming_reemitted_and_turn_finished(tmp_path, monkeypatch):
    session, _fake, _tools = _make_session(tmp_path, monkeypatch, [_final("Hello")])
    events = _collect(session)
    assert [type(event) for event in events] == [TextDelta, TurnFinished]
    assert events[0].text == "Hello"
    assert events[1].reply == "Hello"
    assert events[1].files == ()
    assert session.history_len == 2  # user message + assistant message


def test_tool_call_happy_path_glob_then_write(tmp_path, monkeypatch):
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / "a.md").write_text("delayed", encoding="utf-8")
    (tmp_path / "out").mkdir()
    glob_call = _glob_call("call_1")
    write_call = AdapterToolCall(
        call_id="call_2",
        name="Write",
        arguments={"file_path": "out/result.md", "content": "delayed"},
    )
    script = [
        _tool_request(glob_call),
        _tool_request(write_call),
        _final("written"),
    ]
    session, fake, _tools = _make_session(tmp_path, monkeypatch, script)
    events = _collect(session)
    assert [type(event) for event in events] == [
        ToolCallStarted,
        ToolCallFinished,
        ToolCallStarted,
        ToolCallFinished,
        TextDelta,
        TurnFinished,
    ]
    assert events[1].ok is True
    assert isinstance(events[1].duration_ms, int) and events[1].duration_ms >= 0
    assert events[1].display is None
    assert events[3].ok is True
    assert isinstance(events[3].duration_ms, int) and events[3].duration_ms >= 0
    assert events[3].display is not None
    assert events[3].display["kind"] == "diff"
    assert events[3].display["added"] == 1 and events[3].display["removed"] == 0
    assert events[5].reply == "written"
    assert events[5].files == (FileChange("out/result.md", "created"),)
    assert (tmp_path / "out" / "result.md").read_text(encoding="utf-8") == "delayed"
    # Second request history: user, assistant(tool_calls), paired tool result.
    second = fake.requests[1]["history"]
    assert [message["role"] for message in second] == ["user", "assistant", "tool"]
    result = json.loads(second[2]["content"])
    assert result["ok"] is True
    assert result["data"]["paths"] == ["notes/a.md"]


def test_tool_events_carry_arguments_and_result_envelope(tmp_path, monkeypatch):
    """Tool events expose parsed arguments and the bounded result envelope.

    The envelope travels exactly as the model received it, so a UI can
    render call details without re-reading the workspace.
    """
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / "a.md").write_text("hello", encoding="utf-8")
    glob_call = _glob_call("call_1")
    session, _fake, _tools = _make_session(
        tmp_path, monkeypatch, [_tool_request(glob_call), _final("done")]
    )
    events = _collect(session)
    started = [event for event in events if isinstance(event, ToolCallStarted)]
    finished = [event for event in events if isinstance(event, ToolCallFinished)]
    assert started[0].name == "Glob"
    assert started[0].arguments == {"pattern": "notes/*.md"}
    assert started[0].raw_args is None
    assert finished[0].ok is True
    assert finished[0].error_code is None
    assert isinstance(finished[0].result, dict)
    assert finished[0].result["ok"] is True
    assert finished[0].result["data"]["paths"] == ["notes/a.md"]


def test_invalid_call_started_event_carries_raw_args(tmp_path, monkeypatch):
    """A call whose argument JSON did not parse reports the raw fragment."""
    invalid = ToolCallInvalid(call_id="call_1", name="Write", raw_args="{oops")
    assistant = AssistantDone(
        _assistant(
            tool_calls=[
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "Write", "arguments": "{oops"},
                }
            ]
        )
    )
    session, _fake, _tools = _make_session(
        tmp_path,
        monkeypatch,
        [[invalid, assistant, StreamDone()], _final("recovered")],
    )
    events = _collect(session)
    started = [event for event in events if isinstance(event, ToolCallStarted)][0]
    assert started.arguments is None
    assert started.raw_args == "{oops"
    finished = [event for event in events if isinstance(event, ToolCallFinished)][0]
    assert finished.ok is False
    assert finished.error_code == "invalid_params"
    assert finished.result["error"]["code"] == "invalid_params"


def test_thinking_deltas_pass_through_and_stay_out_of_reply_and_history(
    tmp_path, monkeypatch
):
    """Reasoning deltas are re-emitted for display only.

    They never join the reply text, and the neutral history still carries
    the assistant message's own ThinkingPart untouched.
    """
    message = NeutralMessage(
        role="assistant",
        parts=(ThinkingPart(thinking="thought", signature=None), TextPart(text="Answer")),
    )
    script = [
        [
            AdapterThinkingDelta("thou"),
            AdapterThinkingDelta("ght"),
            AdapterTextDelta("Answer"),
            AssistantDone(message),
            StreamDone(),
        ]
    ]
    session, _fake, _tools = _make_session(tmp_path, monkeypatch, script)
    events = _collect(session)
    assert [type(event) for event in events] == [
        LoopThinkingDelta,
        LoopThinkingDelta,
        TextDelta,
        TurnFinished,
    ]
    assert events[0].text == "thou"
    assert events[3].reply == "Answer"  # the reply contains no thinking text
    assert session.history[-1].parts == (
        ThinkingPart(thinking="thought", signature=None),
        TextPart(text="Answer"),
    )


def test_thinking_text_never_reaches_logs(tmp_path, monkeypatch):
    """No log record emitted during a thinking turn contains reasoning text."""
    import logging as _logging

    message = AssistantDone(
        NeutralMessage(
            role="assistant",
            parts=(ThinkingPart(thinking="secret-reasoning"), TextPart(text="ok")),
        )
    )
    session, _fake, _tools = _make_session(
        tmp_path,
        monkeypatch,
        [[AdapterThinkingDelta("secret-reasoning"), AdapterTextDelta("ok"), message, StreamDone()]],
    )
    snow_logger = _logging.getLogger("snow_agent")
    records: list[_logging.LogRecord] = []

    class Capture(_logging.Handler):
        def emit(self, record: _logging.LogRecord) -> None:
            records.append(record)

    handler = Capture()
    old_level = snow_logger.level
    snow_logger.addHandler(handler)
    snow_logger.setLevel(_logging.INFO)
    try:
        replies = [
            event.reply for event in _collect(session)
            if isinstance(event, TurnFinished)
        ]
        assert replies == ["ok"]
    finally:
        snow_logger.removeHandler(handler)
        snow_logger.setLevel(old_level)
    joined = " ".join(record.getMessage() for record in records)
    assert "secret-reasoning" not in joined


def test_multiple_calls_in_one_batch_paired_in_order(tmp_path, monkeypatch):
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / "a.md").write_text("hello", encoding="utf-8")
    glob_call = _glob_call("call_a")
    grep_call = AdapterToolCall(
        call_id="call_b",
        name="Grep",
        arguments={"query": "hello", "pattern": "notes/*.md"},
    )
    script = [_tool_request(glob_call, grep_call), _final("ok")]
    session, fake, _tools = _make_session(tmp_path, monkeypatch, script)
    events = _collect(session)
    started = [event for event in events if isinstance(event, ToolCallStarted)]
    finished = [event for event in events if isinstance(event, ToolCallFinished)]
    assert [(event.name, event.call_id) for event in started] == [
        ("Glob", "call_a"),
        ("Grep", "call_b"),
    ]
    # Live finishes may race. The next request must still be ordered.
    assert sorted((event.call_id, event.name) for event in finished) == [
        ("call_a", "Glob"),
        ("call_b", "Grep"),
    ]
    history = fake.requests[1]["history"]
    tool_messages = [message for message in history if message["role"] == "tool"]
    assert [message["tool_call_id"] for message in tool_messages] == [
        "call_a",
        "call_b",
    ]
    assert all(json.loads(message["content"])["ok"] for message in tool_messages)


def test_tool_failure_returned_to_model_then_success(tmp_path, monkeypatch):
    read_call = AdapterToolCall(
        call_id="call_1", name="Read", arguments={"file_path": "missing.md"}
    )
    write_call = AdapterToolCall(
        call_id="call_2",
        name="Write",
        arguments={"file_path": "recovered.md", "content": "data"},
    )
    script = [
        _tool_request(read_call),
        _tool_request(write_call),
        _final("recovered"),
    ]
    session, fake, _tools = _make_session(tmp_path, monkeypatch, script)
    events = _collect(session)
    finished = [event for event in events if isinstance(event, ToolCallFinished)]
    assert finished[0].ok is False
    assert finished[0].error_code == "not_found"
    assert finished[1].ok is True
    result = json.loads(fake.requests[1]["history"][2]["content"])
    assert result["ok"] is False
    assert result["error"]["code"] == "not_found"
    assert events[-1].reply == "recovered"
    assert events[-1].files == (FileChange("recovered.md", "created"),)


def test_invalid_json_args_never_executed_and_paired(tmp_path, monkeypatch):
    invalid = ToolCallInvalid(call_id="call_1", name="Write", raw_args="{bad json")
    message = _assistant(
        tool_calls=[
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "Write", "arguments": "{bad json"},
            }
        ]
    )
    script = [[invalid, AssistantDone(message)], _final("understood")]
    session, fake, tools = _make_session(tmp_path, monkeypatch, script)
    events = _collect(session)
    started = [event for event in events if isinstance(event, ToolCallStarted)]
    finished = [event for event in events if isinstance(event, ToolCallFinished)]
    assert [(event.name, event.call_id) for event in started] == [("Write", "call_1")]
    assert finished[0].ok is False
    assert finished[0].error_code == "invalid_params"
    assert tools.changed_files() == ()  # Write was never executed
    result = json.loads(fake.requests[1]["history"][2]["content"])
    assert result["ok"] is False
    assert result["error"]["code"] == "invalid_params"
    assert events[-1].reply == "understood"
    assert events[-1].files == ()
    assert session.history_len == 4


def test_turn_runs_until_final_answer_without_request_cap(tmp_path, monkeypatch):
    """A turn keeps requesting the model until a final answer, without a cap.

    Fifteen consecutive tool rounds still finish as ``TurnFinished`` and
    every round's result is paired in the history the model receives.
    """
    script = [
        _tool_request(_glob_call(f"call_{index}")) for index in range(1, 16)
    ]
    script.append(_final("done after fifteen"))
    session, fake, _tools = _make_session(tmp_path, monkeypatch, script)
    events = _collect(session)
    finished = events[-1]
    assert isinstance(finished, TurnFinished)
    assert finished.reply == "done after fifteen"
    assert finished.files == ()
    assert len(fake.requests) == 16  # 15 tool rounds + the final answer
    started = [event for event in events if isinstance(event, ToolCallStarted)]
    finished_calls = [event for event in events if isinstance(event, ToolCallFinished)]
    assert len(started) == 15 and len(finished_calls) == 15
    assert [call.call_id for call in started] == [
        f"call_{index}" for index in range(1, 16)
    ]
    assert session.history_len == 32  # user + 15 x (assistant + tool) + assistant
    # The last request's history carries all 15 paired tool results.
    last_history = fake.requests[-1]["history"]
    tool_messages = [message for message in last_history if message["role"] == "tool"]
    assert [message["tool_call_id"] for message in tool_messages] == [
        f"call_{index}" for index in range(1, 16)
    ]


def test_turn_events_carry_created_and_modified_files(tmp_path, monkeypatch):
    """Terminal events include both direct writes and subprocess changes in order."""

    def seeded_workspace(name: str) -> Path:
        root = tmp_path / name
        (root / "notes").mkdir(parents=True)
        (root / "notes" / "a.md").write_text("hello\n", encoding="utf-8")
        (root / "out").mkdir()
        return root

    write_call = AdapterToolCall(
        call_id="call_1",
        name="Write",
        arguments={"file_path": "out/new.md", "content": "fresh"},
    )
    edit_call = AdapterToolCall(
        call_id="call_2",
        name="Edit",
        arguments={"file_path": "notes/a.md", "old_string": "hello", "new_string": "hi"},
    )
    bash_call = AdapterToolCall(
        call_id="call_3",
        name="Bash",
        arguments={
            "command": shell_command(
                "printf 'shell-side' > untracked.txt",
                "Set-Content -NoNewline -Encoding ascii untracked.txt shell-side",
            )
        },
    )

    # The terminal event extends the ordered, direct Write/Edit ledger.
    root = seeded_workspace("success")
    script = [
        _tool_request(write_call),
        _tool_request(edit_call),
        _tool_request(bash_call),
        _final("all done"),
    ]
    session, _fake, tools = _make_session(root, monkeypatch, script)
    events = _collect(session)
    finished = events[-1]
    assert isinstance(finished, TurnFinished)
    assert finished.reply == "all done"
    assert finished.files == (
        FileChange("out/new.md", "created"),
        FileChange("notes/a.md", "modified"),
        FileChange("untracked.txt", "created"),
    )
    assert (root / "untracked.txt").read_text(encoding="utf-8") == "shell-side"
    assert tools.changed_files() == finished.files[:2]

    # Failure: the changes made before the failure are reported too.
    root = seeded_workspace("failure")
    script = [
        _tool_request(write_call),
        _tool_request(edit_call),
        _tool_request(bash_call),
        SnowError("model_auth_failed", "rejected"),
    ]
    failed_session, _fake, _tools = _make_session(root, monkeypatch, script)
    events = _collect(failed_session)
    assert isinstance(events[-1], TurnFailed)
    assert events[-1].code == "model_auth_failed"
    assert events[-1].files == (
        FileChange("out/new.md", "created"),
        FileChange("notes/a.md", "modified"),
        FileChange("untracked.txt", "created"),
    )

    # Cancellation: the diff of the executed calls survives the cancel.
    root = seeded_workspace("cancelled")
    cancelled_session, _fake, _tools = _make_session(
        root, monkeypatch, [_tool_request(write_call), _tool_request(edit_call)]
    )

    async def cancel_after_first_call() -> list:
        collected = []
        async for event in cancelled_session.run_turn("task", "key-1"):
            collected.append(event)
            if isinstance(event, ToolCallFinished):
                cancelled_session.cancel()
        return collected

    collected = asyncio.run(cancel_after_first_call())
    assert isinstance(collected[-1], TurnCancelled)
    assert collected[-1].files == (FileChange("out/new.md", "created"),)


@pytest.mark.parametrize("code", ["model_auth_failed", "model_request_timeout"])
def test_adapter_failure_maps_code_and_restores_history(tmp_path, monkeypatch, code):
    failure = SnowError(
        code,
        "The endpoint rejected the credentials (HTTP 401).",
    )
    session, fake, _tools = _make_session(tmp_path, monkeypatch, [failure])
    events = _collect(session)
    assert isinstance(events[-1], TurnFailed)
    assert events[-1].code == code
    assert events[-1].message == failure.message
    assert events[-1].files == ()
    assert len(fake.requests) == 1
    assert session.history_len == 0


def _cut_stream():
    async def generate():
        yield AdapterThinkingDelta("torn thought")
        yield AdapterTextDelta("partial")
        yield AdapterToolCall(
            call_id="call_cut",
            name="Write",
            arguments={"file_path": "unexpected.txt", "content": "bad"},
        )
        raise SnowError("model_stream_interrupted", "The connection was interrupted.")

    return generate


def test_stream_interruption_retries_then_finishes(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_transport_retry, "RETRY_DELAYS_S", (0, 0, 0))
    session, fake, tools = _make_session(tmp_path, monkeypatch, [_cut_stream(), _final("done")])
    events = _collect(session)
    assert [type(event) for event in events] == [
        LoopThinkingDelta, TextDelta, TransportRetry, TextDelta, TurnFinished,
    ]
    assert events[-1].reply == "done"
    assert not any(isinstance(event, ToolCallStarted) for event in events)
    assert not (tmp_path / "unexpected.txt").exists()
    assert tools.changed_files() == ()
    assert len(fake.requests) == 2
    assert session.history_len == 2
    saved = " ".join(
        getattr(part, "text", "") or getattr(part, "thinking", "") or ""
        for message in session.conversation_history
        for part in message.parts
    )
    assert "done" in saved
    assert "partial" not in saved and "torn thought" not in saved


def test_repeated_stream_interruption_stops_after_the_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_transport_retry, "RETRY_DELAYS_S", (0, 0, 0))
    failure = SnowError("model_stream_interrupted", "The connection was interrupted.")
    session, fake, _tools = _make_session(tmp_path, monkeypatch, [failure] * 8)
    events = _collect(session)
    assert isinstance(events[-1], TurnFailed)
    assert events[-1].code == "model_stream_interrupted"
    assert sum(isinstance(event, TransportRetry) for event in events) == 3
    assert len(fake.requests) == 4
    assert session.history_len == 0


def test_transport_retry_keeps_a_fresh_budget_after_a_finished_request(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_transport_retry, "RETRY_DELAYS_S", (0,))
    call = AdapterToolCall(call_id="call_1", name="Glob", arguments={"pattern": "*.md"})
    session, fake, _tools = _make_session(
        tmp_path,
        monkeypatch,
        [
            SnowError("model_stream_interrupted", "cut"),
            _tool_request(call),
            SnowError("model_request_failed", "reset", details={"transient": True}),
            _final("done"),
        ],
    )
    events = _collect(session)
    assert isinstance(events[-1], TurnFinished)
    assert events[-1].reply == "done"
    assert len(fake.requests) == 4
    assert [m.request_metrics.request_no for m in session.conversation_history
            if m.role == "assistant"] == [1, 2]


def test_non_transient_request_failure_is_not_retried(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_transport_retry, "RETRY_DELAYS_S", (0, 0, 0))
    session, fake, _tools = _make_session(
        tmp_path, monkeypatch, [SnowError("model_request_failed", "bad request"), _final("nope")]
    )
    events = _collect(session)
    assert isinstance(events[-1], TurnFailed)
    assert events[-1].code == "model_request_failed"
    assert len(fake.requests) == 1
    assert not any(isinstance(event, TransportRetry) for event in events)


def test_cancel_during_transport_backoff_does_not_send_again(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_transport_retry, "RETRY_DELAYS_S", (0.4,))
    session, fake, _tools = _make_session(
        tmp_path, monkeypatch, [SnowError("model_stream_interrupted", "cut"), _final("late")]
    )

    async def drive() -> list:
        runner = asyncio.create_task(_collect_async(session))
        for _ in range(50):
            if fake.requests:
                break
            await asyncio.sleep(0.01)
        session.cancel()
        return await runner

    started = time.monotonic()
    events = asyncio.run(drive())
    assert time.monotonic() - started < 0.35
    assert isinstance(events[-1], TurnCancelled)
    assert len(fake.requests) == 1
    assert session.history_len == 0


def test_default_transport_retry_delays_are_2_4_8_and_only_resend_failed_request(
    tmp_path, monkeypatch
):
    assert agent_transport_retry.RETRY_DELAYS_S == (2.0, 4.0, 8.0)
    sleeps: list[float] = []
    retry_logs: list[dict[str, Any]] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    def capture_log(event: str, **fields: Any) -> None:
        if event == "agent_transport_retry":
            retry_logs.append(fields)

    monkeypatch.setattr(agent_transport_retry.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(agent_transport_retry, "log_event", capture_log)

    call = AdapterToolCall(
        call_id="c1", name="Write", arguments={"file_path": "once.txt", "content": "ok"}
    )
    blip = SnowError("model_request_failed", "connection reset", details={"transient": True})
    session, fake, tools = _make_session(
        tmp_path,
        monkeypatch,
        [_tool_request(call), blip, _cut_stream(), blip, _final("recovered")],
    )
    events = _collect(session)
    assert isinstance(events[-1], TurnFinished)
    assert events[-1].reply == "recovered"
    assert sleeps == [2.0, 4.0, 8.0]
    assert sum(isinstance(event, TransportRetry) for event in events) == 3
    assert sum(isinstance(event, ToolCallStarted) for event in events) == 1
    assert len(fake.requests) == 5
    assert (tmp_path / "once.txt").read_text() == "ok"
    assert not (tmp_path / "unexpected.txt").exists()
    assert tools.changed_files() == (FileChange("once.txt", "created"),)
    assert [
        (r["attempt"], r["max_attempts"], r["remaining_attempts"], r["delay_s"])
        for r in retry_logs
    ] == [(1, 3, 2, 2.0), (2, 3, 1, 4.0), (3, 3, 0, 8.0)]


def test_transport_retry_timeout_in_config_recovers_past_three_failures(
    tmp_path, snow_config, monkeypatch
):
    snow_config.mkdir(parents=True, exist_ok=True)
    (snow_config / "config.yaml").write_text(
        "agent:\n  transport_retry_timeout: 25s\n", encoding="utf-8"
    )
    now = 100.0
    sleeps: list[float] = []
    retry_logs: list[dict[str, Any]] = []

    async def fake_sleep(delay: float) -> None:
        nonlocal now
        sleeps.append(delay)
        now += delay

    def capture_log(event: str, **fields: Any) -> None:
        if event == "agent_transport_retry":
            retry_logs.append(fields)

    monkeypatch.setattr(agent_transport_retry.time, "monotonic", lambda: now)
    monkeypatch.setattr(agent_transport_retry.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(agent_transport_retry, "log_event", capture_log)

    call = AdapterToolCall(
        call_id="c1", name="Write", arguments={"file_path": "step.txt", "content": "1"}
    )
    blip = SnowError("model_request_failed", "blip", details={"transient": True})
    session, fake, _tools = _make_session(
        tmp_path,
        monkeypatch,
        [_tool_request(call), blip, blip, _cut_stream(), blip, _final("done")],
    )
    events = _collect(session)
    assert isinstance(events[-1], TurnFinished)
    assert events[-1].reply == "done"
    assert sleeps == [2.0, 4.0, 8.0, 8.0]
    assert sum(isinstance(event, TransportRetry) for event in events) == 4
    assert sum(isinstance(event, ToolCallStarted) for event in events) == 1
    assert len(fake.requests) == 6
    assert not (tmp_path / "unexpected.txt").exists()
    assert [
        (r["attempt"], r["delay_s"], r["timeout_s"], r["remaining_s"]) for r in retry_logs
    ] == [
        (1, 2.0, 25.0, 25.0),
        (2, 4.0, 25.0, 23.0),
        (3, 8.0, 25.0, 19.0),
        (4, 8.0, 25.0, 11.0),
    ]


@pytest.mark.parametrize(
    ("raw_timeout", "expected_sleeps"),
    [
        ("1s", [1.0]),
        ("10s", [2.0, 4.0, 4.0]),
        ("25s", [2.0, 4.0, 8.0, 8.0, 3.0]),
    ],
)
def test_transport_retry_timeout_exhaustion_is_bounded_by_config_window(
    tmp_path, snow_config, monkeypatch, raw_timeout, expected_sleeps
):
    snow_config.mkdir(parents=True, exist_ok=True)
    (snow_config / "config.yaml").write_text(
        f"agent:\n  transport_retry_timeout: {raw_timeout}\n", encoding="utf-8"
    )
    now = 50.0
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        nonlocal now
        sleeps.append(delay)
        now += delay

    monkeypatch.setattr(agent_transport_retry.time, "monotonic", lambda: now)
    monkeypatch.setattr(agent_transport_retry.asyncio, "sleep", fake_sleep)

    blip = SnowError("model_request_failed", "down", details={"transient": True})
    session, fake, _tools = _make_session(tmp_path, monkeypatch, [blip] * 12)
    events = _collect(session)
    assert isinstance(events[-1], TurnFailed)
    assert events[-1].code == "model_request_failed"
    assert events[-1].details.get("transient") is True
    assert sleeps == expected_sleeps
    assert len(fake.requests) == len(expected_sleeps) + 1
    assert session.history_len == 0


@pytest.mark.parametrize("cancel", [True, False])
def test_transport_retry_config_timeout_wakes_immediately_for_cancel_or_steer(
    tmp_path, snow_config, monkeypatch, cancel
):
    snow_config.mkdir(parents=True, exist_ok=True)
    (snow_config / "config.yaml").write_text(
        "agent:\n  transport_retry_timeout: 120s\n", encoding="utf-8"
    )
    waiting = asyncio.Event()
    monkeypatch.setattr(
        agent_transport_retry,
        "log_event",
        lambda event, **kw: waiting.set() if event == "agent_transport_retry" else None,
    )
    blip = SnowError("model_request_failed", "reset", details={"transient": True})
    session, fake, _tools = _make_session(tmp_path, monkeypatch, [blip, _final("steered")])

    async def drive() -> list:
        runner = asyncio.create_task(_collect_async(session))
        await asyncio.wait_for(waiting.wait(), timeout=2)
        if cancel:
            session.cancel()
        else:
            session.inbox.enqueue("redirect now", "steer")
        return await asyncio.wait_for(runner, timeout=2)

    started = time.monotonic()
    events = asyncio.run(drive())
    assert time.monotonic() - started < 1.5
    if cancel:
        assert isinstance(events[-1], TurnCancelled)
        assert len(fake.requests) == 1
        assert session.history_len == 0
    else:
        assert isinstance(events[-1], TurnFinished)
        assert len(fake.requests) == 2
        assert sum(isinstance(event, SteerInjected) for event in events) == 1
        assert any(
            m.get("role") == "user" and "redirect now" in str(m.get("content", ""))
            for m in fake.requests[1]["history"]
        )


@pytest.mark.parametrize(
    "yaml_text",
    [
        "agent: not-a-mapping\n",
        "agent:\n  transport_retry_timeout: 0\n",
        "agent:\n  transport_retry_timeout: -5s\n",
        "agent:\n  transport_retry_timeout: true\n",
        "agent:\n  transport_retry_timeout: bogus\n",
    ],
)
def test_invalid_transport_retry_timeout_config_raises_before_request(
    tmp_path, snow_config, monkeypatch, yaml_text
):
    snow_config.mkdir(parents=True, exist_ok=True)
    (snow_config / "config.yaml").write_text(yaml_text, encoding="utf-8")
    session, fake, _tools = _make_session(tmp_path, monkeypatch, [_final("unused")])
    with pytest.raises(SnowError) as exc:
        _collect(session)
    assert exc.value.code == "config_invalid"
    assert fake.requests == []


async def _collect_async(session: AgentSession) -> list:
    events = []
    async for event in session.run_turn("task", "key-1"):
        if not isinstance(event, UsageUpdated):
            events.append(event)
    return events


def test_sdk_clients_use_the_stall_timeout_without_a_total_limit():
    """Both transports wait out the stall timeout and never cap a whole
    response: the official SDK default."""

    async def check() -> None:
        clients = [
            model_transport._openai_sdk_client("https://api.openai.com/v1", "key-1"),
            model_transport._anthropic_sdk_client("https://api.anthropic.com", "key-1"),
        ]
        try:
            for client in clients:
                assert client.timeout.read == 600.0
                assert client.timeout.connect == model_transport._HTTP_CONNECT_TIMEOUT
        finally:
            for client in clients:
                await client.close()

    asyncio.run(check())


def test_transport_timeouts_map_to_model_request_timeout(tmp_path, monkeypatch):
    """A stalled transport is the only source of ``model_request_timeout``.
    Both SDKs wrap httpx2 timeouts in ``APITimeoutError``, and the exception
    they chain tells a failed connection from a stream that stopped sending."""
    schemas = _tools_schemas(tmp_path)

    def _stall(seam: str, entry: ModelEntry, error: Exception) -> SnowError:
        fake = FakeAnthropicHttp().install(monkeypatch, seam)
        fake.responses.append(error)
        adapter = model_adapter.build_adapter(entry)
        with pytest.raises(SnowError) as exc:
            _run_all(adapter.stream([], schemas, "secret-key-1"))
        assert exc.value.code == "model_request_timeout"
        assert "secret-key-1" not in exc.value.message
        assert "secret-key-1" not in json.dumps(exc.value.details)
        return exc.value

    for seam, entry in (
        ("_openai_sdk_client", OPENAI_ENTRY),
        ("_anthropic_sdk_client", ANTHROPIC_ENTRY),
    ):
        silent = _stall(seam, entry, httpx2.ReadTimeout("read timed out"))
        assert f"sent no data for {model_transport._STALL_TIMEOUT:g}s" in silent.message
        assert entry.id in silent.message
        assert "read timed out" not in silent.message
        assert any("unreachable or too slow" in step for step in silent.next_steps)
        refused = _stall(seam, entry, httpx2.ConnectTimeout("connect timed out"))
        assert (
            f"did not connect within {model_transport._HTTP_CONNECT_TIMEOUT:g}s"
            in refused.message
        )


def test_response_outlives_the_stall_timeout_while_data_flows(monkeypatch):
    """Over a real socket, through the SDK client the adapters build: a
    response may take longer than the stall timeout as long as data keeps
    arriving, and only silence fails it. A reasoning model at a high effort
    streams one answer for minutes; a total limit cut that answer."""

    async def scenario(*, silent: bool) -> tuple[list[Any], float]:
        monkeypatch.setattr(model_transport, "_STALL_TIMEOUT", 0.5)

        def frame(finish: str | None) -> bytes:
            chunk = {"choices": [{"index": 0, "delta": {"content": "x"}, "finish_reason": finish}]}
            body = f"data: {json.dumps(chunk)}\n\n".encode()
            return b"%x\r\n%s\r\n" % (len(body), body)

        async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                await reader.readuntil(b"\r\n\r\n")
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                    b"Transfer-Encoding: chunked\r\n\r\n"
                )
                await writer.drain()
                await asyncio.sleep(0.1)
                writer.write(frame(None))
                await writer.drain()
                if silent:
                    # Hold the connection open and send nothing until the
                    # client gives up and closes its side.
                    await reader.read()
                    return
                for index in range(1, 10):
                    # Ten frames 0.1s apart: about twice the stall timeout in all.
                    await asyncio.sleep(0.1)
                    writer.write(frame("stop" if index == 9 else None))
                    await writer.drain()
                writer.write(b"0\r\n\r\n")
                await writer.drain()
            except (ConnectionError, asyncio.CancelledError):
                pass
            finally:
                writer.close()

        server = await asyncio.start_server(handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        entry = ModelEntry(
            "local/stall",
            "local",
            "openai",
            f"http://127.0.0.1:{port}/v1",
            "m",
            Path("/cfg/k.env"),
        )
        events: list[Any] = []
        started = time.monotonic()
        try:
            async for event in model_adapter.build_adapter(entry).stream([], [], "key-1"):
                events.append(event)
        except SnowError as err:
            events.append(err)
        finally:
            server.close()
            await server.wait_closed()
        return events, time.monotonic() - started

    flowing, elapsed = asyncio.run(scenario(silent=False))
    assert [event.text for event in flowing if isinstance(event, AdapterTextDelta)] == ["x"] * 10
    assert isinstance(flowing[-1], StreamDone)
    assert elapsed > 0.5  # the whole response outlived the stall timeout

    silent, _elapsed = asyncio.run(scenario(silent=True))
    assert isinstance(silent[-1], SnowError)
    assert silent[-1].code == "model_request_timeout"
    assert "sent no data for 0.5s" in silent[-1].message


def test_cancel_mid_stream_restores_and_next_turn_works(tmp_path, monkeypatch):
    (tmp_path / "out").mkdir()

    async def scenario() -> tuple[list, AgentSession, FakeAdapter, WorkspaceTools]:
        blocker = asyncio.Event()

        def blocked_stream() -> Any:
            async def gen() -> Any:
                yield AdapterTextDelta("partial")
                await blocker.wait()

            return gen()

        write_call = AdapterToolCall(
            call_id="call_1",
            name="Write",
            arguments={"file_path": "out/x.md", "content": "hi"},
        )
        script: list[Any] = [_tool_request(write_call), blocked_stream]
        session, fake, tools = _make_session(tmp_path, monkeypatch, script)
        events = []
        async for event in session.run_turn("task", "key-1"):
            if isinstance(event, UsageUpdated):
                continue
            events.append(event)
            if isinstance(event, TextDelta):
                session.cancel()
        return events, session, fake, tools

    events, session, fake, tools = asyncio.run(scenario())
    assert [type(event) for event in events] == [
        ToolCallStarted,
        ToolCallFinished,
        TextDelta,
        TurnCancelled,
    ]
    assert events[-1].files == (FileChange("out/x.md", "created"),)
    assert (tmp_path / "out" / "x.md").read_text(encoding="utf-8") == "hi"
    assert session.history_len == 0
    # Next turn runs normally and never re-executes the Write.
    fake.script.append(_final("done"))
    events2 = _collect(session)
    assert isinstance(events2[-1], TurnFinished)
    assert events2[-1].reply == "done"
    assert tools.changed_files() == (FileChange("out/x.md", "created"),)
    assert len(fake.requests) == 3


def test_cancel_mid_stream_closes_stream_and_runs_adapter_finally(
    tmp_path, monkeypatch
):
    (tmp_path / "out").mkdir()

    async def scenario() -> tuple[list, FakeAdapter, bool]:
        finally_ran = {"value": False}

        def blocked_stream() -> Any:
            async def gen() -> Any:
                try:
                    yield AdapterTextDelta("partial")
                    await asyncio.Event().wait()
                finally:
                    finally_ran["value"] = True

            return gen()

        write_call = AdapterToolCall(
            call_id="call_1",
            name="Write",
            arguments={"file_path": "out/x.md", "content": "hi"},
        )
        script: list[Any] = [_tool_request(write_call), blocked_stream]
        session, fake, _tools = _make_session(tmp_path, monkeypatch, script)
        events = []
        async for event in session.run_turn("task", "key-1"):
            if isinstance(event, UsageUpdated):
                continue
            events.append(event)
            if isinstance(event, TextDelta):
                session.cancel()
        return events, fake, finally_ran["value"]

    events, fake, finally_ran = asyncio.run(scenario())
    assert isinstance(events[-1], TurnCancelled)
    assert finally_ran  # the adapter generator's finally ran during teardown
    assert fake.closed_streams == 2  # both requests closed, none leaked running


def test_cancel_between_tool_executions_skips_remaining(tmp_path, monkeypatch):
    (tmp_path / "out").mkdir()

    async def scenario() -> list:
        # Both writes target the same file so the second waits on the per-file lock.
        first = AdapterToolCall(
            call_id="call_1",
            name="Write",
            arguments={"file_path": "out/a.md", "content": "a"},
        )
        second = AdapterToolCall(
            call_id="call_2",
            name="Write",
            arguments={"file_path": "out/a.md", "content": "b"},
        )
        session, _fake, _tools = _make_session(
            tmp_path, monkeypatch, [_tool_request(first, second)]
        )
        events = []
        async for event in session.run_turn("task", "key-1"):
            if isinstance(event, UsageUpdated):
                continue
            events.append(event)
            if isinstance(event, ToolCallFinished):
                session.cancel()
        return events

    events = asyncio.run(scenario())
    assert [type(event) for event in events] == [
        ToolCallStarted,
        ToolCallFinished,
        TurnCancelled,
    ]
    assert events[-1].files == (FileChange("out/a.md", "created"),)
    assert (tmp_path / "out" / "a.md").read_text(encoding="utf-8") == "a"


# ---- cancellation during a running Bash command ---------------------------------


def _bash_with_pid_files(tmp_path: Path) -> AdapterToolCall:
    """A Bash call that records its own and a child's pid, then waits."""
    return AdapterToolCall(
        call_id="call_1",
        name="Bash",
        arguments={
            "command": shell_command(
                "echo $$ > self.pid; sleep 30 & echo $! > child.pid; wait",
                powershell_child("child.pid", "self.pid") + "$p.WaitForExit()",
            ),
            "timeout": 30,
        },
    )


def _wait_pid_files(tmp_path: Path) -> tuple[int, int]:
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if (tmp_path / "self.pid").exists() and (tmp_path / "child.pid").exists():
            return (
                int((tmp_path / "self.pid").read_text()),
                int((tmp_path / "child.pid").read_text()),
            )
        time.sleep(0.02)
    pytest.fail("the Bash command never wrote its pid files")


def _wait_pid_gone(pid: int, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            probe_pid(pid)
        except OSError:
            return
        time.sleep(0.02)
    pytest.fail(f"pid {pid} survived the interrupted turn")


async def _collect_rest(aiter: Any, events: list) -> None:
    """Collect the remaining events of an in-flight turn into ``events``.

    Display-only UsageUpdated events (one per sub-request) are skipped so
    callers keep indexing the behavior-bearing events.
    """
    async for event in aiter:
        if isinstance(event, UsageUpdated):
            continue
        events.append(event)


def _raise_keyboard_interrupt() -> None:
    raise KeyboardInterrupt


def test_cancel_during_running_bash_interrupts_command(tmp_path, monkeypatch):
    """session.cancel() while Bash runs kills the command and its children.

    The turn ends cancelled within a few seconds, the interrupted call has a
    ToolCallStarted but no ToolCallFinished, and the history is restored.
    """
    session, _fake, _tools = _make_session(
        tmp_path, monkeypatch, [_tool_request(_bash_with_pid_files(tmp_path))]
    )

    async def scenario() -> tuple[list, float]:
        events: list = []
        started_at = time.monotonic()
        gen = session.run_turn("task", "key-1")
        aiter = gen.__aiter__()
        first = await aiter.__anext__()
        while isinstance(first, UsageUpdated):  # display-only usage frames
            first = await aiter.__anext__()
        events.append(first)  # ToolCallStarted
        # Drive the rest concurrently so the generator actually enters the
        # Bash execution while the pid files appear.
        rest = asyncio.create_task(_collect_rest(aiter, events))
        # Stop the turn only once both pids are on disk, so the interrupt
        # really hits a live process group.
        while not (
            (tmp_path / "self.pid").exists() and (tmp_path / "child.pid").exists()
        ):
            await asyncio.sleep(0.02)
        session.cancel()
        await asyncio.wait_for(rest, timeout=10)
        return events, time.monotonic() - started_at

    events, elapsed = asyncio.run(scenario())
    assert elapsed < 5.0  # SIGTERM then SIGKILL grace is sub-second
    assert isinstance(events[0], ToolCallStarted)
    assert not any(isinstance(event, ToolCallFinished) for event in events)
    assert isinstance(events[-1], TurnCancelled)
    assert set(events[-1].files) == {
        FileChange("self.pid", "created"), FileChange("child.pid", "created"),
    }
    self_pid, child_pid = _wait_pid_files(tmp_path)
    _wait_pid_gone(self_pid)
    _wait_pid_gone(child_pid)
    assert session.history_len == 0  # cancelled turn leaves no history trace


def test_task_cancel_during_running_bash_leaves_no_processes(tmp_path, monkeypatch):
    """Cancelling the consuming task (the ``snow -p`` Ctrl+C path) unwinds
    the turn: the running command and its children die, nothing lingers."""
    session, _fake, _tools = _make_session(
        tmp_path, monkeypatch, [_tool_request(_bash_with_pid_files(tmp_path))]
    )

    async def scenario() -> list:
        collected: list = []

        async def consume() -> None:
            async for event in session.run_turn("task", "key-1"):
                if isinstance(event, UsageUpdated):
                    continue
                collected.append(event)

        task = asyncio.create_task(consume())
        while not (
            (tmp_path / "self.pid").exists() and (tmp_path / "child.pid").exists()
        ):
            await asyncio.sleep(0.02)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return collected

    collected = asyncio.run(scenario())
    assert any(isinstance(event, ToolCallStarted) for event in collected)
    assert not any(isinstance(event, ToolCallFinished) for event in collected)
    self_pid, child_pid = _wait_pid_files(tmp_path)
    _wait_pid_gone(self_pid)
    _wait_pid_gone(child_pid)
    assert session.history_len == 0


def test_keyboard_interrupt_during_running_bash_leaves_no_processes(
    tmp_path, monkeypatch
):
    """A KeyboardInterrupt in the loop thread mirrors ``snow -p`` + Ctrl+C.

    ``snow -p`` reaches Ctrl+C as SIGINT -> KeyboardInterrupt inside
    ``asyncio.run`` (the signal may be delivered to any thread, so the test
    raises it deterministically in the loop thread). The unwound turn must
    interrupt the command and its children: no process survives.
    """
    session, _fake, _tools = _make_session(
        tmp_path, monkeypatch, [_tool_request(_bash_with_pid_files(tmp_path))]
    )

    async def scenario() -> None:
        loop = asyncio.get_running_loop()

        async def fire_when_running() -> None:
            while not (
                (tmp_path / "self.pid").exists() and (tmp_path / "child.pid").exists()
            ):
                await asyncio.sleep(0.02)
            # Re-raised out of run_forever, exactly like the C-level SIGINT
            # handler interrupting the loop.
            loop.call_soon_threadsafe(_raise_keyboard_interrupt)

        watcher = asyncio.create_task(fire_when_running())
        try:
            async for _event in session.run_turn("task", "key-1"):
                pass
        finally:
            watcher.cancel()

    raised = False
    start = time.monotonic()
    try:
        asyncio.run(scenario())
    except KeyboardInterrupt:
        raised = True
    assert raised, "asyncio.run completed normally despite the interrupt"
    assert time.monotonic() - start < 10.0  # not the 30s Bash timeout
    self_pid, child_pid = _wait_pid_files(tmp_path)
    _wait_pid_gone(self_pid)
    _wait_pid_gone(child_pid)
    assert session.history_len == 0


def test_generator_close_after_tool_call_restores_and_interrupts_safely(
    tmp_path, monkeypatch
):
    """Closing an abandoned turn generator unwinds through GeneratorExit.

    A concurrent ``__anext__`` keeps the generator locked, so the closeable
    suspension point is a yielded event; the handler restores the snapshot
    and a follow-up turn runs normally. (The mid-tool interrupt itself is
    covered by the cancel / task-cancel / SIGINT tests above and by the
    PTY e2e for ``snow -p``.)
    """
    glob_call = _glob_call("call_1")
    session, fake, tools = _make_session(
        tmp_path,
        monkeypatch,
        [_tool_request(glob_call), _tool_request(_bash_with_pid_files(tmp_path))],
    )

    async def scenario() -> None:
        gen = session.run_turn("task", "key-1")
        aiter = gen.__aiter__()
        events = []
        async for event in aiter:
            events.append(event)
            if isinstance(event, ToolCallFinished):
                break  # abandon mid-turn: the next call never executes
        await aiter.aclose()  # GeneratorExit at the suspension point

    asyncio.run(scenario())
    assert session.history_len == 0  # snapshot restored on unwind
    # A fresh turn works and the scripted Bash never ran.
    assert tools.changed_files() == ()
    fake.script.clear()
    fake.script.append(_final("fresh"))
    events = _collect(session)
    assert isinstance(events[-1], TurnFinished)
    assert not (tmp_path / "self.pid").exists()


def test_oversized_tool_result_truncated(tmp_path, monkeypatch):
    """An oversized result of a tool outside the paging set (Bash here; Read,
    Grep, Glob and WebFetch size their pages themselves) is replaced by the
    bounded envelope: ``truncated`` with the limit in the note, ``data`` the
    clipped text, within the limit measured as the loop serializes it."""
    assert "Bash" not in PAGED_TOOLS
    bash_call = AdapterToolCall(
        call_id="call_1", name="Bash", arguments={"command": "cat big.md"}
    )
    script = [_tool_request(bash_call), _final("summarized")]
    limits = LoopLimits(max_tool_result_bytes=500)
    session, fake, tools = _make_session(tmp_path, monkeypatch, script, limits=limits)
    (tmp_path / "big.md").write_text("x" * 1200, encoding="utf-8")
    events = _collect(session)
    finished = [event for event in events if isinstance(event, ToolCallFinished)]
    assert finished[0].ok is True  # the tool itself succeeded
    result = json.loads(fake.requests[1]["history"][2]["content"])
    assert result["ok"] is True
    assert result["truncated"] is True
    assert "500" in result["note"]
    assert serialized_bytes(result) <= 500
    assert isinstance(result["data"], str)


def test_oversized_webfetch_page_reaches_the_model_as_text_with_its_continuation(
    tmp_path, monkeypatch
):
    """A page full of tabs and newlines is half again as large once stored, far
    over the loop bound. WebFetch sizes its page itself, so the loop leaves the
    envelope alone: the model reads the page as plain text, ending in the path
    of the file the whole page was saved to and the line to continue at."""
    config_dir = tmp_path / "state"
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(config_dir))
    body = ("1\t2\t3\n" * 20_000).encode()
    monkeypatch.setattr(
        web_fetch,
        "fetch",
        lambda url, **kwargs: WebResponse(
            status=200,
            headers={},
            body=body,
            truncated=False,
            content_type="text/plain",
            charset=None,
        ),
    )
    fetch_call = AdapterToolCall(
        call_id="call_1", name="WebFetch", arguments={"url": "https://example.test/data.tsv"}
    )
    script = [_tool_request(fetch_call), _final("done")]
    fake = FakeAdapter(script)
    monkeypatch.setattr(agent_loop, "build_adapter", lambda _entry, *_args: fake)
    session = AgentSession(OPENAI_ENTRY, AgentTools(tmp_path, config_dir=config_dir))
    events = _collect(session)
    finished = [event for event in events if isinstance(event, ToolCallFinished)]
    assert finished[0].ok is True
    stored = fake.requests[1]["history"][2]["content"]
    result = json.loads(stored)
    assert "truncated" not in result  # the loop left the envelope alone
    assert serialized_bytes(result) > 64 * 1024
    assert result["data"]["next"] == 8193
    assert Path(result["data"]["saved_path"]).read_bytes() == body
    model_text = tool_result_text("WebFetch", stored)
    assert model_text.startswith("Fetched https://example.test/data.tsv\n1\t2\t3\n")
    assert model_text.endswith(" Continue reading with the Read tool at offset: 8193]")


def test_paged_tool_result_bypasses_loop_bound(tmp_path, monkeypatch):
    """A paging tool's result is delivered as the tool returned it even when
    its serialized envelope exceeds the loop bound: the page budget is the
    text the model receives, which the tool already kept within bounds."""
    assert "Read" in PAGED_TOOLS
    read_call = AdapterToolCall(
        call_id="call_1", name="Read", arguments={"file_path": "big.md"}
    )
    script = [_tool_request(read_call), _final("summarized")]
    limits = LoopLimits(max_tool_result_bytes=500)
    session, fake, tools = _make_session(tmp_path, monkeypatch, script, limits=limits)
    (tmp_path / "big.md").write_text("x" * 4000, encoding="utf-8")
    events = _collect(session)
    finished = [event for event in events if isinstance(event, ToolCallFinished)]
    assert finished[0].ok is True
    result = json.loads(fake.requests[1]["history"][2]["content"])
    assert result["ok"] is True
    assert "truncated" not in result  # the loop left the envelope alone
    assert result["data"]["truncated"] is False
    assert serialized_bytes(result) > 500  # far over the loop bound, untouched
    assert len(result["data"]["lines"]) == 1


def test_tool_execution_crash_fails_turn_and_restores_history(
    tmp_path, monkeypatch
):
    glob_call = _glob_call("call_1")
    session, fake, tools = _make_session(
        tmp_path, monkeypatch, [_tool_request(glob_call), _final("unused")]
    )

    def exploding(call, view):
        raise RuntimeError("simulated batch worker crash outside tool execution")

    monkeypatch.setattr(session, "_run_tool", exploding)
    events = _collect(session)
    assert [type(event) for event in events] == [ToolCallStarted, TurnFailed]
    assert events[-1].code == "tool_execution_failed"
    assert events[-1].files == ()
    assert session.history_len == 0  # history restored to the pre-turn snapshot
    assert len(fake.requests) == 1  # no further model request


def test_turn_in_progress_guard(tmp_path, monkeypatch):
    async def scenario() -> str:
        def blocked_stream() -> Any:
            async def gen() -> Any:
                yield AdapterTextDelta("partial")
                await asyncio.Event().wait()

            return gen()

        session, fake, _tools = _make_session(tmp_path, monkeypatch, [blocked_stream])
        turn = session.run_turn("first", "key-1")
        await turn.__anext__()  # start the turn; it now blocks mid-stream
        code = ""
        try:
            async for _event in session.run_turn("second", "key-1"):
                pass
        except SnowError as err:
            code = err.code
        await turn.aclose()  # abandons the blocked turn and closes its stream
        assert code == "turn_in_progress"
        # The abandoned turn cleaned up: a fresh turn works again.
        fake.script.append(_final("ok"))
        events = []
        async for event in session.run_turn("third", "key-1"):
            events.append(event)
        assert isinstance(events[-1], TurnFinished)
        return code

    asyncio.run(scenario())


# ---- openai adapter tests -----------------------------------------------------------


def _openai_chunks() -> list[dict]:
    def tool_delta(
        index: int, call_id: str | None, name: str | None, args: str
    ) -> dict:
        return {
            "index": index,
            "id": call_id,
            "function": {"name": name, "arguments": args},
        }

    def chunk(
        content: str | None = None,
        tool_calls: list[dict] | None = None,
        finish: str | None = None,
    ) -> dict:
        return {
            "choices": [
                {
                    "delta": {"content": content, "tool_calls": tool_calls or []},
                    "finish_reason": finish,
                }
            ]
        }

    return [
        chunk(content="He"),
        chunk(content="y"),
        chunk(tool_calls=[tool_delta(0, "call_a", "Glob", '{"pat')]),
        chunk(tool_calls=[tool_delta(1, "call_b", "Read", '{"file_pa')]),
        chunk(tool_calls=[tool_delta(0, None, None, 'tern":"n"}')]),
        chunk(tool_calls=[tool_delta(1, None, None, 'th":"x.md"}')]),
        chunk(content="!"),
        chunk(finish="tool_calls"),
    ]


def _tools_schemas(tmp_path: Path) -> list[dict]:
    return WorkspaceTools(tmp_path).schemas()


def _openai_sse(chunks: list[dict[str, Any]]) -> list[bytes]:
    """Chat Completions SSE frames, including the terminal ``[DONE]`` line."""
    frames = [f"data: {json.dumps(chunk)}\n\n".encode() for chunk in chunks]
    frames.append(b"data: [DONE]\n\n")
    return frames


def _openai_json(request: httpx2.Request) -> dict[str, Any]:
    return json.loads(request.content)


def test_openai_request_kwargs(tmp_path, monkeypatch):
    fake = FakeAnthropicHttp().install(monkeypatch, "_openai_sdk_client")
    fake.responses.append(_openai_sse(_openai_chunks()))
    adapter = model_adapter.build_adapter(replace(OPENAI_ENTRY, max_tokens=65536))
    events = _collect_adapter(adapter, _tools_schemas(tmp_path), "key-1")
    request = fake.requests[0]
    body = _openai_json(request)
    assert "max_tokens" not in body and "max_completion_tokens" not in body
    assert str(request.url) == "https://api.example.com/v1/chat/completions"
    assert body["model"] == "gpt-6-luna"
    assert request.headers["authorization"] == "Bearer key-1"
    assert "key-1" not in request.content.decode()
    assert body["stream"] is True
    assert body["reasoning_effort"] == "none"  # gpt-6-luna with tools
    assert body["tools"][0]["function"]["name"] == "Glob"
    assert isinstance(events[-1], StreamDone)
    assert fake.closed  # adapter closes the HTTP client


def test_openai_reasoning_effort_only_for_luna_with_tools(tmp_path, monkeypatch):
    chunks = [
        {
            "choices": [
                {"delta": {"content": "ok", "tool_calls": []}, "finish_reason": "stop"}
            ]
        }
    ]
    fake = FakeAnthropicHttp().install(monkeypatch, "_openai_sdk_client")
    fake.responses.extend(_openai_sse(chunks) for _ in range(3))
    schemas = _tools_schemas(tmp_path)
    other_entry = ModelEntry(
        id="other",
        provider="openai",
        protocol="openai",
        base_url="https://api.example.com/v1",
        model="some-other-model",
        api_key_path=Path("/cfg/k.env"),
    )
    _run_all(_run_stream(model_adapter.build_adapter(OPENAI_ENTRY), schemas, "key-1"))
    _run_all(_run_stream(model_adapter.build_adapter(other_entry), schemas, "key-1"))
    # gpt-6-luna WITHOUT tools also omits reasoning_effort
    _run_all(_run_stream(model_adapter.build_adapter(OPENAI_ENTRY), [], "key-1"))
    bodies = [_openai_json(request) for request in fake.requests]
    assert bodies[0]["reasoning_effort"] == "none"
    assert "tools" in bodies[0]
    assert "reasoning_effort" not in bodies[1]
    assert "reasoning_effort" not in bodies[2]
    assert "tools" not in bodies[2]


def test_openai_stream_aggregation(tmp_path, monkeypatch):
    fake = FakeAnthropicHttp().install(monkeypatch, "_openai_sdk_client")
    fake.responses.append(_openai_sse(_openai_chunks()))
    adapter = model_adapter.build_adapter(OPENAI_ENTRY)
    events = _collect_adapter(adapter, _tools_schemas(tmp_path), "key-1")
    deltas = [event for event in events if isinstance(event, AdapterTextDelta)]
    assert "".join(event.text for event in deltas) == "Hey!"
    calls = [event for event in events if isinstance(event, AdapterToolCall)]
    assert [(c.call_id, c.name, c.arguments) for c in calls] == [
        ("call_a", "Glob", {"pattern": "n"}),
        ("call_b", "Read", {"file_path": "x.md"}),
    ]
    done = [event for event in events if isinstance(event, AssistantDone)][0]
    message = done.message
    assert message["role"] == "assistant"
    assert message["content"] == "Hey!"
    assert [tc["id"] for tc in message["tool_calls"]] == ["call_a", "call_b"]
    assert message["tool_calls"][0]["function"]["arguments"] == '{"pattern":"n"}'
    assert message["tool_calls"][1]["function"]["arguments"] == '{"file_path":"x.md"}'
    assert fake.closed  # adapter closes the HTTP client


def test_openai_tool_results_message(tmp_path):
    adapter = model_adapter.build_adapter(OPENAI_ENTRY)
    calls = [
        AdapterToolCall(call_id="call_a", name="Glob", arguments={"pattern": "*"}),
        ToolCallInvalid(call_id="call_b", name="Write", raw_args="{oops"),
    ]
    results = [
        {"ok": True, "data": {"paths": []}},
        {"ok": False, "error": {"code": "invalid_params", "message": "bad"}},
    ]
    messages = adapter.tool_results_message(calls, results)
    assert [message["role"] for message in messages] == ["tool", "tool"]
    assert messages[0]["tool_call_id"] == "call_a"
    assert json.loads(messages[0]["content"]) == {"ok": True, "data": {"paths": []}}
    assert messages[1]["tool_call_id"] == "call_b"
    assert json.loads(messages[1]["content"])["error"]["code"] == "invalid_params"


def test_openai_tool_names_arrive_declared(tmp_path, monkeypatch):
    """A lowercase name or another agent's spelling reaches the turn events and
    the history as the declared one, so the tool runs and the TUI shows it."""
    fake = FakeAnthropicHttp().install(monkeypatch, "_openai_sdk_client")
    fake.responses.append(
        _openai_sse(
            [
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_a",
                                        "function": {
                                            "name": "read",
                                            "arguments": '{"file_path":"x.md"}',
                                        },
                                    },
                                    {
                                        "index": 1,
                                        "id": "call_b",
                                        "function": {
                                            "name": "shell",
                                            "arguments": '{"command":"ls"}',
                                        },
                                    },
                                    {
                                        "index": 2,
                                        "id": "call_c",
                                        "function": {"name": "grep", "arguments": '{"pattern":'},
                                    },
                                ]
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                }
            ]
        )
    )
    adapter = model_adapter.build_adapter(OPENAI_ENTRY)
    events = _collect_adapter(adapter, _tools_schemas(tmp_path), "key-1")
    calls = [event for event in events if isinstance(event, AdapterToolCall)]
    assert [(c.call_id, c.name) for c in calls] == [("call_a", "Read"), ("call_b", "Bash")]
    assert [event.name for event in events if isinstance(event, ToolCallInvalid)] == ["Grep"]
    done = [event for event in events if isinstance(event, AssistantDone)][0]
    parts = [part for part in done.message.parts if isinstance(part, ToolCallPart)]
    assert [part.name for part in parts] == ["Read", "Bash", "Grep"]


def test_openai_tool_results_reach_the_model_as_plain_text(tmp_path):
    """Workspace tool and WebFetch results are encoded as text; a failure is
    its message and a tool outside them keeps its stored content."""
    adapter = model_adapter.build_adapter(OPENAI_ENTRY)
    calls = [
        AdapterToolCall(call_id="call_a", name="Grep", arguments={"pattern": "delay"}),
        AdapterToolCall(call_id="call_b", name="Read", arguments={"file_path": "x.md"}),
        AdapterToolCall(call_id="call_c", name="WebFetch", arguments={"url": "https://e.test"}),
        AdapterToolCall(call_id="call_d", name="WebSearch", arguments={"query": "e"}),
    ]
    results = [
        {
            "ok": True,
            "data": {
                "matches": [{"path": "a.md", "line": 2, "text": "delay"}],
                "files": [],
                "truncated": False,
            },
            "note": "Parameter 'query' was applied as 'pattern'.",
        },
        {"ok": False, "error": {"code": "not_found", "message": "File not found: 'x.md'."}},
        {"ok": True, "data": {"url": "https://e.test", "title": "Page", "text": "Body.\n"}},
        {"ok": True, "data": {"query": "e", "results": []}},
    ]
    encoded = adapter.encode_history(adapter.tool_results_message(calls, results))
    assert [(message["tool_call_id"], message["content"]) for message in encoded] == [
        (
            "call_a",
            "Found 1 match\na.md:\n  Line 2: delay\n(Parameter 'query' was applied as 'pattern'.)",
        ),
        ("call_b", "File not found: 'x.md'."),
        ("call_c", "Fetched https://e.test (title: Page)\nBody.\n"),
        ("call_d", json.dumps(results[3])),
    ]


def test_openai_error_mapping_and_interrupted_stream(tmp_path, monkeypatch):
    schemas = _tools_schemas(tmp_path)

    def _auth() -> None:
        fake = FakeAnthropicHttp().install(monkeypatch, "_openai_sdk_client")
        fake.responses.append((401, b'{"error":{"message":"secret-key-1"}}'))
        adapter = model_adapter.build_adapter(OPENAI_ENTRY)
        with pytest.raises(SnowError) as exc:
            _run_all(adapter.stream([], schemas, "secret-key-1"))
        assert exc.value.code == "model_auth_failed"
        assert "secret-key-1" not in exc.value.message
        assert "secret-key-1" not in json.dumps(exc.value.details)

    def _rate() -> None:
        fake = FakeAnthropicHttp().install(monkeypatch, "_openai_sdk_client")
        fake.responses.append((429, b'{"error":{"message":"slow down"}}'))
        adapter = model_adapter.build_adapter(OPENAI_ENTRY)
        with pytest.raises(SnowError) as exc:
            _run_all(adapter.stream([], schemas, "key"))
        assert exc.value.code == "model_rate_limited"
        assert "slow down" not in exc.value.message

    def _generic() -> None:
        fake = FakeAnthropicHttp().install(monkeypatch, "_openai_sdk_client")
        fake.responses.append(RuntimeError("boom"))
        adapter = model_adapter.build_adapter(OPENAI_ENTRY)
        with pytest.raises(SnowError) as exc:
            _run_all(adapter.stream([], schemas, "key"))
        assert exc.value.code == "model_request_failed"
        assert "boom" not in exc.value.message

    def _interrupted() -> None:
        fake = FakeAnthropicHttp().install(monkeypatch, "_openai_sdk_client")
        chunks = [
            {
                "choices": [
                    {
                        "delta": {"content": "partial", "tool_calls": []},
                        "finish_reason": None,
                    }
                ]
            }
        ]
        fake.responses.append(_openai_sse(chunks))
        adapter = model_adapter.build_adapter(OPENAI_ENTRY)
        with pytest.raises(SnowError) as exc:
            _run_all(adapter.stream([], schemas, "key"))
        assert exc.value.code == "model_stream_interrupted"

    _auth()
    _rate()
    _generic()
    _interrupted()


# ---- anthropic adapter tests --------------------------------------------------------


def _anthropic_text_frames() -> list[bytes]:
    return [
        _sse({"type": "message_start", "message": {"role": "assistant"}}),
        _sse({"type": "content_block_start", "index": 0,
              "content_block": {"type": "text", "text": ""}}),
        _sse({"type": "content_block_delta", "index": 0,
              "delta": {"type": "text_delta", "text": "hi"}}),
        _sse({"type": "content_block_stop", "index": 0}),
        _sse({"type": "message_delta", "delta": {"stop_reason": "end_turn"}}),
        _sse({"type": "message_stop"}),
    ]


def _anthropic_mixed_frames() -> list[bytes]:
    return [
        _sse({"type": "content_block_start", "index": 0,
              "content_block": {"type": "thinking", "thinking": ""}}),
        _sse({"type": "content_block_delta", "index": 0,
              "delta": {"type": "thinking_delta", "thinking": "step "}}),
        _sse({"type": "content_block_delta", "index": 0,
              "delta": {"type": "signature_delta", "signature": "sig=="}}),
        _sse({"type": "content_block_delta", "index": 0,
              "delta": {"type": "thinking_delta", "thinking": "one"}}),
        _sse({"type": "content_block_stop", "index": 0}),
        _sse({"type": "content_block_start", "index": 1,
              "content_block": {"type": "text", "text": ""}}),
        _sse({"type": "content_block_delta", "index": 1,
              "delta": {"type": "text_delta", "text": "Answer"}}),
        _sse({"type": "content_block_stop", "index": 1}),
        _sse({"type": "content_block_start", "index": 2,
              "content_block": {"type": "tool_use", "id": "toolu_1",
                                "name": "Glob", "input": {}}}),
        _sse({"type": "content_block_delta", "index": 2,
              "delta": {"type": "input_json_delta", "partial_json": '{"pattern"'}}),
        _sse({"type": "content_block_delta", "index": 2,
              "delta": {"type": "input_json_delta", "partial_json": ':"*.md"}'}}),
        _sse({"type": "content_block_stop", "index": 2}),
        _sse({"type": "message_delta", "delta": {"stop_reason": "tool_use"}}),
        _sse({"type": "message_stop"}),
    ]


def test_anthropic_request_shape(tmp_path, monkeypatch):
    fake = FakeAnthropicHttp().install(monkeypatch)
    fake.responses.append(_anthropic_text_frames())
    adapter = model_adapter.build_adapter(ANTHROPIC_ENTRY)
    schemas = _tools_schemas(tmp_path)
    _collect_adapter(adapter, schemas, "key-2")
    request = fake.requests[0]
    assert request.method == "POST"
    assert str(request.url) == "https://api.minimaxi.com/anthropic/v1/messages"
    assert request.headers["authorization"] == "Bearer key-2"
    assert request.headers["anthropic-version"] == "2026-10-21"
    assert request.headers["content-type"] == "application/json"
    body = json.loads(request.content)
    assert body["model"] == "MiniMax-M3.1-flash"  # exact upstream id, no prefix
    assert body["stream"] is True
    assert body["max_tokens"] == ANTHROPIC_MAX_TOKENS
    assert body["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "hi"}]}
    ]
    tool = body["tools"][0]
    assert set(tool) == {"name", "description", "input_schema"}
    assert tool["name"] == "Glob"
    assert tool["input_schema"] == schemas[0]["parameters"]
    assert fake.closed


def test_anthropic_max_tokens_from_models_yaml(tmp_path, monkeypatch):
    path = tmp_path / "models.yaml"
    path.write_text("""\
models:
  - id: standalone
    provider: relay
    protocol: anthropic
    base_url: https://example.com
    model: standalone
    api_key_file: k.env
    max_tokens: 65536
providers:
  - id: nested
    protocol: anthropic
    base_url: https://example.com
    api_key_file: k.env
    thinking_params:
      budget:
        max: 4095
        template: {thinking: {type: enabled, budget_tokens: "$value"}}
    models:
      - id: limited
        max_tokens: 4096
        reasoning_options: [{type: budget_tokens}]
      - id: original
""", encoding="utf-8")
    fake = FakeAnthropicHttp().install(monkeypatch)
    for entry in load_models_config(path).entries:
        adapter = model_adapter.build_adapter(entry)
        choices = thinking_choices(entry)
        fake.responses.append(_anthropic_text_frames())
        _run_all(adapter.stream([], [], "key", thinking=choices[-1] if choices else None))
    bodies = [json.loads(request.content) for request in fake.requests]
    assert [body["max_tokens"] for body in bodies] == [65536, 4096, 32768]
    assert bodies[1]["thinking"] == {"type": "enabled", "budget_tokens": 4095}


def test_anthropic_checks_runtime_thinking_before_sending(monkeypatch):
    fake = FakeAnthropicHttp().install(monkeypatch)
    adapter = model_adapter.build_adapter(replace(ANTHROPIC_ENTRY, max_tokens=4096))
    choice = ThinkingChoice(label="thinking: on", kind="toggle", enabled=True)
    with pytest.raises(SnowError, match="thinking.budget_tokens") as exc:
        _run_all(adapter.stream([], [], "key", thinking=choice))
    assert exc.value.code == "model_config_invalid" and not fake.requests


def test_anthropic_sends_subagent_role_in_the_system_field(monkeypatch):
    fake = FakeAnthropicHttp().install(monkeypatch)
    fake.responses.append(_anthropic_text_frames())
    adapter = model_adapter.build_adapter(ANTHROPIC_ENTRY)
    history = [
        NeutralMessage("system", (TextPart("Role instruction"),)),
        adapter.user_message("Assigned task"),
    ]
    _run_all(adapter.stream(history, [], "key"))
    body = json.loads(fake.requests[0].content)
    assert body["system"] == "Role instruction"
    assert body["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "Assigned task"}]}
    ]


def test_anthropic_minimax_v1_url_and_header_overrides(tmp_path, monkeypatch):
    fake = FakeAnthropicHttp().install(monkeypatch)
    fake.responses.append(_anthropic_text_frames())
    entry = ModelEntry(
        id="minimax/MiniMax-M3.1-flash",
        provider="minimax",
        protocol="anthropic",
        base_url="https://api.minimax.io/anthropic/v1",
        model="MiniMax-M3.1-flash",
        api_key_path=Path("/cfg/m.env"),
        headers={
            "x-api-key": "{api_key}",
            "anthropic-version": "2023-06-01",
            "x-custom-gateway": "legacy",
        },
    )
    adapter = model_adapter.build_adapter(entry)
    _collect_adapter(adapter, [], "legacy-key-9")
    request = fake.requests[0]
    assert str(request.url) == "https://api.minimax.io/anthropic/v1/messages"
    assert request.headers["x-api-key"] == "legacy-key-9"
    assert request.headers["anthropic-version"] == "2023-06-01"
    assert request.headers["x-custom-gateway"] == "legacy"


def test_anthropic_omits_tools_key_when_empty(tmp_path, monkeypatch):
    fake = FakeAnthropicHttp().install(monkeypatch)
    fake.responses.append(_anthropic_text_frames())
    adapter = model_adapter.build_adapter(ANTHROPIC_ENTRY)
    _collect_adapter(adapter, [], "key-2")
    body = json.loads(fake.requests[0].content)
    assert "tools" not in body


def test_anthropic_stream_assembles_native_blocks(tmp_path, monkeypatch):
    fake = FakeAnthropicHttp().install(monkeypatch)
    frames = _anthropic_mixed_frames()
    # One SSE frame straddles two transport chunks (a packet boundary); the
    # SDK SSE decoder must reassemble it before parsing.
    chunks = [*frames[:3], frames[3][:25], frames[3][25:], *frames[4:]]
    fake.responses.append(chunks)
    adapter = model_adapter.build_adapter(ANTHROPIC_ENTRY)
    events = _collect_adapter(adapter, _tools_schemas(tmp_path), "key-2")
    deltas = [event for event in events if isinstance(event, AdapterTextDelta)]
    assert [event.text for event in deltas] == ["Answer"]
    thinking = [event for event in events if isinstance(event, AdapterThinkingDelta)]
    assert [event.text for event in thinking] == ["step ", "one"]
    assert events[2] == model_adapter.ThinkingEnded()
    calls = [event for event in events if isinstance(event, AdapterToolCall)]
    assert len(calls) == 1
    assert calls[0].call_id == "toolu_1"
    assert calls[0].arguments == {"pattern": "*.md"}
    done = [event for event in events if isinstance(event, AssistantDone)][0]
    assert done.message.role == "assistant"
    assert done.message.parts == (
        ThinkingPart(thinking="step one", signature="sig=="),
        TextPart(text="Answer"),
        ToolCallPart(
            call_id="toolu_1",
            name="Glob",
            arguments={"pattern": "*.md"},
            raw_args='{"pattern":"*.md"}',
        ),
    )
    encoded = adapter.encode_history([done.message])[0]["content"]
    assert encoded == [
        {"type": "thinking", "thinking": "step one", "signature": "sig=="},
        {"type": "text", "text": "Answer"},
        {
            "type": "tool_use",
            "id": "toolu_1",
            "name": "Glob",
            "input": {"pattern": "*.md"},
        },
    ]
    assert isinstance(events[-1], StreamDone)


def test_anthropic_tool_results_message_in_call_order(tmp_path):
    """The model receives plain text and a failed call is flagged as an error."""
    adapter = model_adapter.build_adapter(ANTHROPIC_ENTRY)
    calls = [
        AdapterToolCall(call_id="toolu_1", name="Glob", arguments={"pattern": "*"}),
        AdapterToolCall(call_id="toolu_2", name="Read", arguments={"file_path": "a.md"}),
    ]
    results = [
        {"ok": True, "data": {"paths": ["a.md"]}},
        {"ok": False, "error": {"code": "not_found", "message": "gone"}},
    ]
    neutral_messages = adapter.tool_results_message(calls, results)
    # what the session stores stays the envelope
    assert json.loads(neutral_messages[0].parts[0].content) == {
        "ok": True,
        "data": {"paths": ["a.md"]},
    }
    encoded = adapter.encode_history(neutral_messages)
    assert len(encoded) == 1
    message = encoded[0]
    assert message["role"] == "user"
    blocks = message["content"]
    assert blocks == [
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": "a.md"},
        {"type": "tool_result", "tool_use_id": "toolu_2", "content": "gone", "is_error": True},
    ]


def _anthropic_tool_call_frames(name: str, arguments: str = '{"pattern":"*.md"}') -> list[bytes]:
    return [
        _sse({"type": "message_start", "message": {"role": "assistant"}}),
        _sse(
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "tool_use", "id": "toolu_1", "name": name, "input": {}},
            }
        ),
        _sse(
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "input_json_delta", "partial_json": arguments},
            }
        ),
        _sse({"type": "content_block_stop", "index": 0}),
        _sse({"type": "message_delta", "delta": {"stop_reason": "tool_use"}}),
        _sse({"type": "message_stop"}),
    ]


def _anthropic_empty(reason="max_tokens") -> list[bytes]:
    return [
        _sse({"type": "message_start", "message": {"role": "assistant", "content": []}}),
        _sse({"type": "message_delta", "delta": {"stop_reason": reason},
              "usage": {"output_tokens": 32768}}),
        _sse({"type": "message_stop"}),
    ]


def _assert_empty_response_prompt(prompt: str) -> None:
    assert "output limit before producing any answer text or tool call" in prompt
    assert "reasoning is not in this context" in prompt
    assert "next concrete step immediately with a tool call or a brief answer" in prompt
    assert "Continue from where you stopped" not in prompt


def test_anthropic_continue_after_tool_without_replaying_or_saving_empty_step(
    tmp_path, monkeypatch,
):
    fake = FakeAnthropicHttp().install(monkeypatch)
    fake.responses = [
        _anthropic_tool_call_frames(
            "Bash",
            json.dumps(
                {
                    "command": shell_command(
                        "printf x >> count.txt",
                        "Add-Content -NoNewline -Encoding ascii count.txt x",
                    )
                }
            ),
        ),
        _anthropic_empty(),
        _anthropic_empty(),
        _anthropic_text_frames(),
    ]
    tools = WorkspaceTools(tmp_path)
    session = AgentSession(ANTHROPIC_ENTRY, tools)
    try:
        events = _collect(session)
    finally:
        tools.close()
    assert isinstance(events[-1], TurnFinished) and events[-1].reply == "hi"
    assert events[-1].usage.session_requests == 4
    assert events[-1].usage.session_usage.output_tokens == 65536
    assert (tmp_path / "count.txt").read_text() == "x"
    assert not any(isinstance(e, TransportRetry) for e in events)
    roles = [m.role for m in session.conversation_history]
    assert roles == ["user", "assistant", "tool", "assistant"]
    assert session.conversation_history[-1].request_metrics.request_no == 2
    for req in fake.requests[2:]:
        result, prompt = json.loads(req.content)["messages"][-1]["content"]
        assert result["type"] == "tool_result" and result["tool_use_id"] == "toolu_1"
        assert prompt["type"] == "text"
        _assert_empty_response_prompt(prompt["text"])


@pytest.mark.parametrize("reason", ["end_turn", "refusal", "https://private/key"])
def test_anthropic_empty_without_output_limit_rolls_back_immediately(
    tmp_path, monkeypatch, reason,
):
    fake = FakeAnthropicHttp().install(monkeypatch)
    fake.responses = [_anthropic_empty(reason)]
    session = AgentSession(ANTHROPIC_ENTRY, WorkspaceTools(tmp_path))
    failure = _collect(session)[-1]
    assert isinstance(failure, TurnFailed) and failure.code == "model_empty_response"
    assert failure.details == {
        "stop_reason": "unknown" if reason.startswith("https") else reason,
        "output_tokens": 32768,
    }
    assert len(fake.requests) == 1 and not session.conversation_history


def test_truncated_thinking_then_normal_tool_resets_continuations(tmp_path, monkeypatch):
    thought = NeutralMessage("assistant", (ThinkingPart("private"), TextPart("  ")))
    empty = [
        AdapterThinkingDelta("private"), AdapterTextDelta("  "),
        AssistantDone(thought), StreamDone(stop_reason="length"),
    ]
    call = AdapterToolCall("one", "Glob", {"pattern": "*.md"})
    tool = [*_tool_request(call), StreamDone(stop_reason="tool_calls")]
    script = [empty, empty, tool, empty, empty, _final("done")]
    session, fake, _ = _make_session(tmp_path, monkeypatch, script)
    events = _collect(session)
    assert isinstance(events[-1], TurnFinished) and events[-1].reply == "done"
    assert sum(isinstance(e, ToolCallFinished) for e in events) == 1
    assert len(fake.requests) == 6
    assert events[-1].usage.session_requests == 6
    for index in (1, 2, 4, 5):
        history = fake.requests[index]["history"]
        assert "private" not in repr(history)
        assert history[-1]["role"] == "user"
        _assert_empty_response_prompt(history[-1]["content"])
        assert ("last continuation" in history[-1]["content"]) == (index in (2, 5))
    assert fake.requests[3]["history"][-1]["role"] == "tool"
    assert "private" not in repr(session.conversation_history)
    assert "output limit" not in repr(session.conversation_history)


def _cut_text(text):
    return [*_final(text)[:-1], StreamDone(stop_reason="length")]


def test_partial_answers_continue_in_context_and_join_without_internal_prompts(
    tmp_path, monkeypatch,
):
    session, fake, _ = _make_session(tmp_path, monkeypatch, [
        _cut_text("The re"), _cut_text("sult is "), _final("42."),
    ])
    events = _collect(session)
    assert isinstance(events[-1], TurnFinished)
    assert events[-1].reply == "The result is 42."
    assert "".join(e.text for e in events if isinstance(e, TextDelta)) == events[-1].reply
    assert events[-1].usage.session_requests == 3
    for index, prefix in enumerate(("The re", "sult is "), 1):
        messages = fake.requests[index]["history"]
        assert messages[-2]["content"] == prefix
        assert messages[-1]["role"] == "user"
        assert "Continue from where you stopped" in messages[-1]["content"]
        assert "smaller tasks" in messages[-1]["content"]
        assert ("last continuation" in messages[-1]["content"]) == (index == 2)
        assert sum("output limit" in (m["content"] or "") for m in messages) == 1
    assert [m.display_text() for m in session.conversation_history] == [
        "task", "The re", "sult is ", "42.",
    ]
    assert not session.conversation_history[1].progress.can_finish
    assert session.progress_snapshot.can_finish


def test_third_limit_stops_even_with_text_and_complete_tool_calls(tmp_path, monkeypatch):
    first = AdapterToolCall("a", "Write", {"file_path": "one", "content": "ok"})
    last = AdapterToolCall("b", "Write", {"file_path": "two", "content": "no"})
    session, fake, _ = _make_session(tmp_path, monkeypatch, [
        _cut_text("partial"), [*_tool_request(first), StreamDone(stop_reason="length")],
        [*_tool_request(last), StreamDone(stop_reason="length")], _final("unexpected"),
    ])
    events = _collect(session)
    failed = events[-1]
    assert isinstance(failed, TurnFailed) and failed.code == "model_response_truncated"
    assert len(fake.requests) == 3 and fake.requests[-1]["history"][-1]["role"] == "tool"
    assert [e.call_id for e in events if isinstance(e, ToolCallStarted)] == ["a"]
    assert failed.files == (FileChange("one", "created"),)
    assert not (tmp_path / "two").exists()
    assert not session.conversation_history and "partial" not in repr(failed)


@pytest.mark.parametrize("after_tool", [False, True])
def test_empty_limit_recovers_without_a_saved_response_marker(tmp_path, monkeypatch, after_tool):
    script = []
    if after_tool:
        call = AdapterToolCall("one", "Glob", {"pattern": "*.md"})
        script.append([*_tool_request(call), StreamDone(stop_reason="tool_calls")])
    thought = NeutralMessage("assistant", (ThinkingPart("private"),))
    script.extend([
        [AssistantDone(thought), StreamDone(stop_reason="max_tokens")],
        _limited("budget"), _final("answer"),
    ])
    session, fake, _ = _make_session(tmp_path, monkeypatch, script)
    saved = []
    paused = _collect_visible(session.run_turn("task", "k", save_recovery=saved.append))
    assert paused[-1].code == "model_quota_exhausted"
    payload = json.loads(agent_recovery.encode_pending(saved[-1]))
    del payload["empty_limited_response"]
    pending = agent_recovery.decode_pending(json.dumps(payload))
    events = _collect_visible(session.run_turn("task", "k", pending=pending))
    assert events[-1].reply == "answer"
    assert fake.requests[-1]["history"] == fake.requests[-2]["history"]
    _assert_empty_response_prompt(fake.requests[-1]["history"][-1]["content"])


def test_empty_limit_after_partial_answer_survives_quota_recovery(tmp_path, monkeypatch):
    thought = NeutralMessage("assistant", (ThinkingPart("private"),))
    session, fake, _ = _make_session(tmp_path, monkeypatch, [
        _cut_text("one "), [AssistantDone(thought), StreamDone(stop_reason="max_tokens")],
        _limited("budget"), _final("answer"),
    ])
    saved = []
    paused = _collect_visible(session.run_turn("task", "k", save_recovery=saved.append))
    assert paused[-1].code == "model_quota_exhausted"
    payload = agent_recovery.encode_pending(saved[-1])
    assert "private" not in payload and "output limit" not in payload
    pending = agent_recovery.decode_pending(payload)
    events = _collect_visible(session.run_turn("task", "k", pending=pending))
    messages = fake.requests[2]["history"]
    assert messages == fake.requests[3]["history"]
    assert messages[-2]["content"] == "one "
    _assert_empty_response_prompt(messages[-1]["content"])
    assert events[-1].reply == "one answer"


@pytest.mark.parametrize("last_cut", [True, False])
def test_limit_streak_and_partial_answer_survive_quota_recovery(tmp_path, monkeypatch, last_cut):
    last = _cut_text("third") if last_cut else _final("complete")
    session, fake, _ = _make_session(tmp_path, monkeypatch, [
        _cut_text("one "), _cut_text("two "), _limited("budget"), last,
    ])
    saved = []
    paused = _collect_visible(session.run_turn("task", "k", save_recovery=saved.append))
    assert paused[-1].code == "model_quota_exhausted"
    pending = agent_recovery.decode_pending(agent_recovery.encode_pending(saved[-1]))
    events = _collect_visible(session.run_turn("task", "k", pending=pending))
    assert fake.requests[2]["history"] == fake.requests[3]["history"]
    assert len(fake.requests) == 4
    if last_cut:
        assert events[-1].code == "model_response_truncated"
    else:
        assert events[-1].reply == "one two complete"


@pytest.mark.parametrize("raw", ["", '{"file_path":"bad","content":"fragment'])
def test_chat_length_preserves_complete_sibling_and_rejects_cut_arguments(
    tmp_path, monkeypatch, raw,
):
    fake = FakeAnthropicHttp().install(monkeypatch, "_openai_sdk_client")
    calls = [
        {"index": 0, "id": "a", "type": "function", "function": {
            "name": "Write", "arguments": '{"file_path":"good","content":"ok"}',
        }},
        {"index": 1, "id": "b", "type": "function", "function": {
            "name": "Write", "arguments": raw,
        }},
    ]
    fake.responses = [
        _openai_sse([{"choices": [{
            "delta": {"content": "step", "tool_calls": calls}, "finish_reason": "length",
        }]}]),
        _openai_sse([{"choices": [{"delta": {"content": "done"}, "finish_reason": "stop"}]}]),
    ]
    session = AgentSession(OPENAI_ENTRY, WorkspaceTools(tmp_path))
    events = _collect(session)
    assert events[-1].reply == "done" and (tmp_path / "good").read_text() == "ok"
    assert not (tmp_path / "bad").exists()
    assert {e.call_id: e.error_code for e in events if isinstance(e, ToolCallFinished)} == {
        "a": None,
        "b": "tool_arguments_truncated",
    }
    messages = _openai_json(fake.requests[1])["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant", "tool", "tool"]
    assert messages[1]["content"] == "step"
    assert messages[-1]["tool_call_id"] == "b"
    assert "smaller tool calls" in messages[-1]["content"]
    assert "fragment" not in str(messages)


@pytest.mark.parametrize("closed", [False, True])
def test_anthropic_max_tokens_rejects_unclosed_or_invalid_arguments(
    tmp_path, monkeypatch, closed,
):
    fake = FakeAnthropicHttp().install(monkeypatch)
    raw = '{"file_path":"bad","content":"partial"}'
    frames = _anthropic_tool_call_frames("Write", raw[:-2] if closed else raw)
    fake.responses = [
        frames[:4 if closed else 3] + _anthropic_empty()[1:], _anthropic_text_frames(),
    ]
    session = AgentSession(ANTHROPIC_ENTRY, WorkspaceTools(tmp_path))
    events = _collect(session)
    assert events[-1].reply == "hi" and not (tmp_path / "bad").exists()
    assert [e.error_code for e in events if isinstance(e, ToolCallFinished)] == [
        "tool_arguments_truncated",
    ]
    result, = json.loads(fake.requests[1].content)["messages"][-1]["content"]
    assert result["type"] == "tool_result" and result["is_error"]
    assert "smaller tool calls" in result["content"]


@pytest.mark.parametrize("recovers", [True, False])
def test_anthropic_529_retries_only_request_after_bash(tmp_path, monkeypatch, recovers):
    monkeypatch.setattr(agent_transport_retry, "HTTP_529_DELAYS_S", (0, 0, 0))
    fake = FakeAnthropicHttp().install(monkeypatch)
    rejected = (529, b'{"error":{"type":"overloaded_error","message":"private"}}')
    fake.responses = [
        _anthropic_tool_call_frames(
            "Bash",
            json.dumps(
                {
                    "command": shell_command(
                        "printf x >> count.txt && printf ran",
                        "Add-Content -NoNewline -Encoding ascii count.txt x; echo ran",
                    )
                }
            ),
        ),
        rejected,
        rejected,
        rejected,
        _anthropic_text_frames() if recovers else rejected,
    ]
    tools = WorkspaceTools(tmp_path)
    session = AgentSession(ANTHROPIC_ENTRY, tools)
    try:
        events = _collect(session)
    finally:
        tools.close()

    assert len(fake.requests) == 5
    assert sum(isinstance(e, TransportRetry) for e in events) == 3
    assert sum(isinstance(e, ToolCallStarted) for e in events) == 1
    assert not any(isinstance(e, ModelRecoveryWait) for e in events)
    assert (tmp_path / "count.txt").read_text() == "x"
    assert events[-1].files == (FileChange("count.txt", "created"),)
    requests = [json.loads(req.content) for req in fake.requests[1:]]
    assert requests == [requests[0]] * 4
    result, = requests[0]["messages"][-1]["content"]
    assert result["type"] == "tool_result" and result["tool_use_id"] == "toolu_1"
    assert "ran" in result["content"]
    if recovers:
        assert isinstance(events[-1], TurnFinished) and events[-1].reply == "hi"
        assert [m.request_metrics.request_no for m in session.conversation_history
                if m.role == "assistant"] == [1, 2]
        assert sum(isinstance(p, ToolResultPart) for m in session.conversation_history
                   for p in m.parts) == 1
    else:
        assert isinstance(events[-1], TurnFailed) and events[-1].code == "model_request_failed"
        assert "HTTP 529" in events[-1].message and "3 retries" in events[-1].message
        assert events[-1].recovery is None and session.history_len == 0
        assert "private" not in repr(events[-1])


@pytest.mark.parametrize("cancel", [True, False])
def test_anthropic_529_wait_wakes_for_cancel_or_steer(tmp_path, monkeypatch, cancel):
    fake = FakeAnthropicHttp().install(monkeypatch)
    fake.responses = [(529, b""), _anthropic_text_frames()]
    tools = WorkspaceTools(tmp_path)
    session = AgentSession(ANTHROPIC_ENTRY, tools)
    waiting = asyncio.Event()
    monkeypatch.setattr(agent_transport_retry, "HTTP_529_DELAYS_S", (60,))
    monkeypatch.setattr(agent_transport_retry, "log_event", lambda *a, **kw: waiting.set())

    async def drive():
        runner = asyncio.create_task(_collect_async(session))
        await asyncio.wait_for(waiting.wait(), timeout=3)
        if cancel:
            session.cancel()
        else:
            session.inbox.enqueue("change course", "steer")
        return await asyncio.wait_for(runner, timeout=3)

    try:
        events = asyncio.run(drive())
    finally:
        tools.close()
    if cancel:
        assert isinstance(events[-1], TurnCancelled) and len(fake.requests) == 1
        assert session.history_len == 0
    else:
        assert isinstance(events[-1], TurnFinished) and len(fake.requests) == 2
        assert sum(isinstance(e, SteerInjected) for e in events) == 1
        assert fake.requests[1].content.count(b"change course") == 1


def test_anthropic_tool_names_arrive_declared(tmp_path, monkeypatch):
    fake = FakeAnthropicHttp().install(monkeypatch)
    fake.responses.append(_anthropic_tool_call_frames("glob"))
    adapter = model_adapter.build_adapter(ANTHROPIC_ENTRY)
    events = _collect_adapter(adapter, _tools_schemas(tmp_path), "key-2")
    calls = [event for event in events if isinstance(event, AdapterToolCall)]
    assert [(c.call_id, c.name, c.arguments) for c in calls] == [
        ("toolu_1", "Glob", {"pattern": "*.md"})
    ]
    done = [event for event in events if isinstance(event, AssistantDone)][0]
    parts = [part for part in done.message.parts if isinstance(part, ToolCallPart)]
    assert [part.name for part in parts] == ["Glob"]


def test_openai_reasoning_content_streams_thinking_delta(tmp_path, monkeypatch):
    """``reasoning_content`` deltas stream as ThinkingDelta and still build
    the assistant message's ThinkingPart."""
    chunks = [
        {
            "choices": [
                {"delta": {"reasoning_content": "think ", "content": None}, "finish_reason": None}
            ]
        },
        {
            "choices": [
                {"delta": {"reasoning_content": "hard", "content": None}, "finish_reason": None}
            ]
        },
        {"choices": [{"delta": {"content": "Answer"}, "finish_reason": "stop"}]},
    ]
    fake = FakeAnthropicHttp().install(monkeypatch, "_openai_sdk_client")
    fake.responses.append(_openai_sse(chunks))
    adapter = model_adapter.build_adapter(OPENAI_ENTRY)
    events = _collect_adapter(adapter, [], "key-1")
    thinking = [event for event in events if isinstance(event, AdapterThinkingDelta)]
    assert [event.text for event in thinking] == ["think ", "hard"]
    deltas = [event for event in events if isinstance(event, AdapterTextDelta)]
    assert [event.text for event in deltas] == ["Answer"]
    done = [event for event in events if isinstance(event, AssistantDone)][0]
    assert done.message.parts == (
        ThinkingPart(thinking="think hard", signature=None),
        TextPart(text="Answer"),
    )


def test_chat_thinking_ends_when_tool_arguments_start(tmp_path, monkeypatch):
    chunks = [{"choices": [{"delta": {"reasoning_content": "plan"}}]}, *_openai_chunks()[2:]]
    fake = FakeAnthropicHttp().install(monkeypatch, "_openai_sdk_client")
    fake.responses.append(_openai_sse(chunks))
    adapter = model_adapter.build_adapter(OPENAI_ENTRY)
    events = _collect_adapter(adapter, _tools_schemas(tmp_path), "key-1")
    assert events[:3] == [
        AdapterThinkingDelta("plan"), model_adapter.ThinkingEnded(), AdapterTextDelta("!")
    ]
    assert events.count(model_adapter.ThinkingEnded()) == 1


def test_chat_reasoning_multistep_restore_and_switch(tmp_path, monkeypatch):
    cache = tmp_path / "missing.json"
    monkeypatch.setattr("snow_agent.core.provider_catalog.catalog_cache_path", lambda: cache)
    entry = replace(
        OPENAI_ENTRY, id="local-alias", model="deepseek-v4.1-flash", provider="opencode",
        base_url="https://opencode.ai/inference/go/openai/v1",
    )
    fake = FakeAnthropicHttp().install(monkeypatch, "_openai_sdk_client")

    def thought(text):
        return {"choices": [{"delta": {"reasoning_content": text}}]}

    for cid in ("a", "b"):
        call = {"index": 0, "id": cid, "function": {"name": "Glob", "arguments": "{}"}}
        fake.responses.append(_openai_sse([
            thought("private "), thought(cid),
            {"choices": [{"delta": {"tool_calls": [call]}, "finish_reason": "tool_calls"}]},
        ]))
    fake.responses.append(_openai_sse([thought("private final"), *_finish_chunks()]))
    session = AgentSession(entry, WorkspaceTools(tmp_path))
    assert _collect(session)[-1].reply == "ok"
    for index in (1, 2):
        sent = _openai_json(fake.requests[index])["messages"]
        assert [m["role"] for m in sent] == ["user"] + ["assistant", "tool"] * index
        for assistant, tool, cid in zip(sent[1::2], sent[2::2], "ab"[:index], strict=True):
            assert assistant["reasoning_content"] == "private " + cid
            assert assistant["content"] is None
            assert assistant["tool_calls"][0]["id"] == tool["tool_call_id"] == cid
            assert "reasoning_content" not in tool

    store = SessionStore(base_dir=tmp_path / "cfg")
    sid = new_session_id()
    store.commit_turn(
        session_id=sid, cwd=str(tmp_path), model_id=entry.id, thinking=None,
        user_text="task", reply="ok", files=[], delta_messages=session.conversation_history,
    )
    restored = store.load_session(sid).messages
    assert restored == session.conversation_history
    exported = store.show_session(sid, include_messages=True)["messages"]
    assert exported[1]["parts"][0]["thinking"] == "private a"
    assert "reasoning_source" not in json.dumps(exported)
    resumed = AgentSession(entry, WorkspaceTools(tmp_path), initial_history=restored)
    fake.responses.append(_openai_sse(_finish_chunks()))
    assert _collect(resumed)[-1].reply == "ok"
    sent = _openai_json(fake.requests[-1])["messages"]
    assert [m.get("reasoning_content") for m in sent if m["role"] == "assistant"] == [
        "private a", "private b", "private final",
    ]
    for other in (
        replace(entry, provider="other"), replace(entry, model="deepseek-v4-pro"),
        replace(entry, base_url="https://api.deepseek.com/v1"), ANTHROPIC_ENTRY,
    ):
        switched = model_adapter.build_adapter(other).encode_history(restored)
        assert "private" not in json.dumps(switched)
        assert "Glob" in json.dumps(switched)
    legacy = replace(restored[1], reasoning_source=None)
    assert "private" not in json.dumps(resumed.adapter.encode_history([legacy]))
    fake.responses.append(_openai_sse(_finish_chunks()))
    _run_all(resumed.adapter.stream(restored, [], "key-1"))
    assert "private" not in fake.requests[-1].content.decode()


@pytest.mark.parametrize(("model", "effort", "trace"), [
    ("deepseek-flash", "low", "first step\n"),
    ("deepseek-flash", "max", ""),
    ("gateway/unlisted-alias", "low", "first step\n"),
])
def test_chat_custom_gateway_replays_tool_reasoning(
    tmp_path, monkeypatch, model, effort, trace,
):
    cache = tmp_path / "missing.json"
    monkeypatch.setattr("snow_agent.core.provider_catalog.catalog_cache_path", lambda: cache)
    entry = replace(OPENAI_ENTRY, provider="custom", model=model, reasoning=False)
    fake = FakeAnthropicHttp().install(monkeypatch, "_openai_sdk_client")
    fake.responses.append(_openai_sse([
        {"choices": [{"delta": {"reasoning_content": trace}}]}, *_openai_chunks()[2:],
    ]))
    fake.responses.append(_openai_sse(_finish_chunks()))
    choice = ThinkingChoice(label=effort, kind="effort", effort=effort)
    session = AgentSession(entry, WorkspaceTools(tmp_path), thinking=choice)
    assert _collect(session)[-1].reply == "ok"
    first, second = map(_openai_json, fake.requests)
    assert first["reasoning_effort"] == second["reasoning_effort"] == effort
    user, assistant, *results = second["messages"]
    assert [call["id"] for call in assistant["tool_calls"]] == ["call_a", "call_b"]
    assert [result["tool_call_id"] for result in results] == ["call_a", "call_b"]
    assert all("reasoning_content" not in msg for msg in [user, *results])
    if trace:
        assert assistant["reasoning_content"] == trace
    else:
        assert "reasoning_content" not in assistant


@pytest.mark.parametrize("field", ["reasoning_content", "content", "reasoning_details", None])
def test_chat_replays_actual_field_independently_of_catalog(tmp_path, monkeypatch, field):
    cache = tmp_path / "catalog.json"
    monkeypatch.setattr("snow_agent.core.provider_catalog.catalog_cache_path", lambda: cache)
    entry = replace(OPENAI_ENTRY, provider="local", model="other-model", reasoning=True)
    catalog = {
        "local": {"api": "https://different.example", "models": {
            entry.model: {"interleaved": {"field": "reasoning_content"}},
        }},
        "actual": {"api": entry.base_url + "/", "models": {
            entry.model: {"interleaved": {"field": field}},
        }},
    }
    cache.write_text(json.dumps({"fetched_at": 1, "catalog": catalog}))
    fake = FakeAnthropicHttp().install(monkeypatch, "_openai_sdk_client")
    fake.responses.append(_openai_sse([
        {"choices": [{"delta": {"reasoning_content": "trace"}}]}, *_finish_chunks(),
    ]))
    adapter = model_adapter.build_adapter(entry)
    done = next(e for e in _collect_adapter(adapter, [], "key-1") if isinstance(e, AssistantDone))
    expected = {"role": "assistant", "content": "ok", "reasoning_content": "trace"}
    assert adapter.encode_history([done.message]) == [expected]
    cache.write_text("broken")
    assert model_adapter.build_adapter(entry).encode_history([done.message]) == [expected]


def test_chat_structured_reasoning_survives_tools_and_restore(tmp_path, monkeypatch):
    entry = replace(OPENAI_ENTRY, provider="relay", model="dynamic", reasoning=False)
    fake = FakeAnthropicHttp().install(monkeypatch, "_openai_sdk_client")
    details = [
        {"type": "reasoning.text", "text": "step", "signature": None, "index": 0},
        {"type": "reasoning.text", "text": " two", "signature": "private-sig", "index": 0},
        {"type": "reasoning.encrypted", "data": "private-data", "index": 1,
         "extra": {"nested": [1, None]}},
    ]
    fake.responses.append(_openai_sse([
        {"choices": [{"delta": {"reasoning_details": details[:1]}}]},
        {"choices": [{"delta": {"reasoning_details": details[1:]}}]},
        *_openai_chunks()[2:],
    ]))
    fake.responses.append(_openai_sse(_finish_chunks()))
    session = AgentSession(entry, WorkspaceTools(tmp_path))
    assert _collect(session)[-1].reply == "ok"
    sent = _openai_json(fake.requests[1])["messages"]
    assert sent[1]["reasoning_details"] == details
    assert "reasoning_content" not in sent[1]
    assert all("reasoning_details" not in msg for msg in [sent[0], *sent[2:]])

    store = SessionStore(base_dir=tmp_path / "cfg")
    sid = new_session_id()
    store.commit_turn(
        session_id=sid, cwd=str(tmp_path), model_id=entry.id, thinking=None,
        user_text="task", reply="ok", files=[], delta_messages=session.conversation_history,
    )
    restored = store.load_session(sid).messages
    assert restored == session.conversation_history
    exported = store.show_session(sid, include_messages=True)["messages"]
    assert "private-" not in json.dumps(exported)
    assert all(p["type"] != "opaque_reasoning" for p in exported[1]["parts"])
    assert model_adapter.build_adapter(entry).encode_history(restored)[1] == sent[1]
    switched = model_adapter.build_adapter(replace(entry, base_url="https://new.example"))
    assert "private-" not in json.dumps(switched.encode_history(restored))
    assert "private-" not in json.dumps(session.adapter.encode_history(restored, with_tools=False))
    legacy = replace(restored[1], reasoning_source=None)
    assert "reasoning_details" not in session.adapter.encode_history([legacy])[0]


def test_chat_fallback_removes_only_explicitly_rejected_fields(tmp_path, monkeypatch):
    fake = FakeAnthropicHttp().install(monkeypatch, "_openai_sdk_client")
    delta = {
        "reasoning_content": "trace",
        "reasoning_details": [{"type": "reasoning.text", "text": "trace"}],
    }
    fake.responses.extend([
        _openai_sse([{"choices": [{"delta": delta}]}, *_openai_chunks()[2:]]),
        (400, b'{"error":{"message":"Unknown parameter: stream_options"}}'),
        (422, b'{"detail":[{"type":"extra_forbidden","loc":["body","messages",1,'
              b'"reasoning_details"],"msg":"Extra inputs are not permitted"}]}'),
        (400, b'{"error":{"message":"Unsupported field: messages[1].reasoning_content"}}'),
        _openai_sse(_finish_chunks()),
    ])
    session = AgentSession(OPENAI_ENTRY, WorkspaceTools(tmp_path))
    assert _collect(session)[-1].reply == "ok"
    _, initial, no_options, text_only, final = map(_openai_json, fake.requests)
    assert initial.pop("stream_options") == {"include_usage": True}
    assert initial == no_options
    assert no_options["messages"][1].pop("reasoning_details") == delta["reasoning_details"]
    assert no_options == text_only
    assert text_only["messages"][1].pop("reasoning_content") == "trace"
    assert text_only == final
    assert session.adapter.encode_history(session.conversation_history)[1] == initial["messages"][1]


@pytest.mark.parametrize("message", [
    "The reasoning_content in the thinking mode must be passed back to the API.",
    "Invalid signature for reasoning_details",
    "Unsupported format in reasoning_content",
    "Unknown parameter: unrelated",
    "Unsupported field: reasoning_details",
])
def test_chat_does_not_drop_required_reasoning_or_retry_unrelated_errors(
    tmp_path, monkeypatch, message,
):
    fake = FakeAnthropicHttp().install(monkeypatch, "_openai_sdk_client")
    fake.responses.extend([
        _openai_sse([
            {"choices": [{"delta": {"reasoning_content": "trace"}}]}, *_openai_chunks()[2:],
        ]),
        (400, json.dumps({"error": {"message": message}}).encode()),
    ])
    events = _collect(AgentSession(OPENAI_ENTRY, WorkspaceTools(tmp_path)))
    assert isinstance(events[-1], TurnFailed)
    assert len(fake.requests) == 2


def test_anthropic_history_replays_thinking_and_redacted_thinking_blocks(
    tmp_path, monkeypatch
):
    fake = FakeAnthropicHttp().install(monkeypatch)
    frames_with_redacted = [
        _sse(
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "thinking", "thinking": ""},
            }
        ),
        _sse(
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "step one"},
            }
        ),
        _sse(
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "signature_delta", "signature": "sig=="},
            }
        ),
        _sse({"type": "content_block_stop", "index": 0}),
        _sse(
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {
                    "type": "redacted_thinking",
                    "data": "encrypted-redacted-payload-42",
                },
            }
        ),
        _sse({"type": "content_block_stop", "index": 1}),
        _sse(
            {
                "type": "content_block_start",
                "index": 2,
                "content_block": {"type": "text", "text": ""},
            }
        ),
        _sse(
            {
                "type": "content_block_delta",
                "index": 2,
                "delta": {"type": "text_delta", "text": "Checking files"},
            }
        ),
        _sse({"type": "content_block_stop", "index": 2}),
        _sse(
            {
                "type": "content_block_start",
                "index": 3,
                "content_block": {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": "Glob",
                    "input": {},
                },
            }
        ),
        _sse(
            {
                "type": "content_block_delta",
                "index": 3,
                "delta": {
                    "type": "input_json_delta",
                    "partial_json": '{"pattern":"*"}',
                },
            }
        ),
        _sse({"type": "content_block_stop", "index": 3}),
        _sse({"type": "message_stop"}),
    ]
    fake.responses.append(frames_with_redacted)
    fake.responses.append(_anthropic_text_frames())
    adapter = model_adapter.build_adapter(ANTHROPIC_ENTRY)
    schemas = _tools_schemas(tmp_path)
    events = _collect_adapter(adapter, schemas, "key-2")
    assistant_msg = [event for event in events if isinstance(event, AssistantDone)][0].message
    assert any(isinstance(p, RedactedThinkingPart) for p in assistant_msg.parts)
    other = model_adapter.build_adapter(replace(ANTHROPIC_ENTRY, model="other"))
    assert [p["type"] for p in other.encode_history([assistant_msg])[0]["content"]] == [
        "text", "tool_use",
    ]
    history = [adapter.user_message("read the notes"), assistant_msg]
    history.extend(
        adapter.tool_results_message(
            [AdapterToolCall(call_id="toolu_1", name="Glob", arguments={"pattern": "*"})],
            [{"ok": True, "data": {"paths": []}}],
        )
    )
    _run_all(adapter.stream(history, schemas, "key-2"))
    sent = json.loads(fake.requests[1].content)["messages"]
    replayed_blocks = sent[1]["content"]
    assert replayed_blocks[0] == {
        "type": "thinking",
        "thinking": "step one",
        "signature": "sig==",
    }
    assert replayed_blocks[1] == {
        "type": "redacted_thinking",
        "data": "encrypted-redacted-payload-42",
    }
    assert replayed_blocks[2] == {"type": "text", "text": "Checking files"}
    assert replayed_blocks[3] == {
        "type": "tool_use",
        "id": "toolu_1",
        "name": "Glob",
        "input": {"pattern": "*"},
    }
    assert sent[2]["content"][0]["tool_use_id"] == "toolu_1"


def test_anthropic_invalid_json_and_interrupted_stream(tmp_path, monkeypatch):
    def _invalid() -> None:
        fake = FakeAnthropicHttp().install(monkeypatch)
        frames = [
            _sse({"type": "content_block_start", "index": 0,
                  "content_block": {"type": "tool_use", "id": "toolu_1",
                                    "name": "Write", "input": {}}}),
            _sse({"type": "content_block_delta", "index": 0,
                  "delta": {"type": "input_json_delta", "partial_json": "{oops"}}),
            _sse({"type": "content_block_stop", "index": 0}),
            _sse({"type": "message_stop"}),
        ]
        fake.responses.append(frames)
        adapter = model_adapter.build_adapter(ANTHROPIC_ENTRY)
        events = _collect_adapter(adapter, _tools_schemas(tmp_path), "key")
        invalid = [event for event in events if isinstance(event, ToolCallInvalid)]
        assert len(invalid) == 1
        assert invalid[0].call_id == "toolu_1"
        assert invalid[0].raw_args == "{oops"
        done = [event for event in events if isinstance(event, AssistantDone)][0]
        encoded = adapter.encode_history([done.message])[0]
        assert encoded["content"][0]["input"] == {}

    def _interrupted() -> None:
        fake = FakeAnthropicHttp().install(monkeypatch)
        frames = [
            _sse({"type": "content_block_start", "index": 0,
                  "content_block": {"type": "text", "text": ""}}),
            _sse({"type": "content_block_delta", "index": 0,
                  "delta": {"type": "text_delta", "text": "partial"}}),
        ]
        fake.responses.append(frames)
        adapter = model_adapter.build_adapter(ANTHROPIC_ENTRY)
        with pytest.raises(SnowError) as exc:
            _run_all(adapter.stream([], _tools_schemas(tmp_path), "key"))
        assert exc.value.code == "model_stream_interrupted"

    def _error_event() -> None:
        fake = FakeAnthropicHttp().install(monkeypatch)
        frames = [_sse({"type": "error", "error": {"type": "authentication_error"}})]
        fake.responses.append(frames)
        adapter = model_adapter.build_adapter(ANTHROPIC_ENTRY)
        with pytest.raises(SnowError) as exc:
            _run_all(adapter.stream([], _tools_schemas(tmp_path), "key"))
        assert exc.value.code == "model_auth_failed"
        assert "key-1" not in exc.value.message

    _invalid()
    _interrupted()
    _error_event()


def test_anthropic_orphan_delta_block_dropped_from_history(tmp_path, monkeypatch):
    fake = FakeAnthropicHttp().install(monkeypatch)
    frames = [
        _sse({"type": "content_block_delta", "index": 0,
              "delta": {"type": "text_delta", "text": "orphan"}}),
        _sse({"type": "message_stop"}),
    ]
    fake.responses.append(frames)
    adapter = model_adapter.build_adapter(ANTHROPIC_ENTRY)
    events = _collect_adapter(adapter, [], "key")
    done = [event for event in events if isinstance(event, AssistantDone)][0]
    assert done.message.parts == ()  # no orphan block in neutral message
    assert isinstance(events[-1], StreamDone)


def test_anthropic_status_and_transport_errors(tmp_path, monkeypatch):
    def _expect(item: Any, code: str, api_key: str = "key-secret") -> SnowError:
        fake = FakeAnthropicHttp().install(monkeypatch)
        fake.responses.append(item)
        adapter = model_adapter.build_adapter(ANTHROPIC_ENTRY)
        with pytest.raises(SnowError) as exc:
            _run_all(adapter.stream([], [], api_key))
        assert exc.value.code == code
        assert api_key not in exc.value.message
        assert api_key not in json.dumps(exc.value.details)
        return exc.value

    auth = _expect(
        (401, b'{"error":{"type":"authentication_error"}}'), "model_auth_failed"
    )
    assert "authentication_error" not in auth.message  # body never surfaces
    assert any("key file" in step for step in auth.next_steps)
    assert _expect((403, b"forbidden"), "model_auth_failed")
    assert _expect((429, b'{"error":{"type":"rate_limit_error"}}'), "model_rate_limited")
    for kind, code in (("rate_limit_error", "model_rate_limited"),
                       ("insufficient_quota", "model_quota_exhausted"),
                       ("authentication_error", "model_auth_failed")):
        error = _expect((529, json.dumps({"error": {"type": kind}}).encode()), code)
        assert not error.details.get("transient")
    not_found = _expect(
        (404, b'{"error":{"type":"not_found_error"}}'), "model_request_failed"
    )
    assert any("base_url" in step for step in not_found.next_steps)
    server = _expect((500, b"upstream exploded"), "model_request_failed")
    assert "upstream exploded" not in server.message
    connect = _expect(httpx2.ConnectError("connection refused"), "model_request_failed")
    assert "connection refused" not in connect.message


# ---- isolation ------------------------------------------------------------------


def test_two_sessions_carry_only_their_own_credentials(tmp_path, monkeypatch):
    openai_http = FakeAnthropicHttp().install(monkeypatch, "_openai_sdk_client")
    openai_http.responses.append(
        _openai_sse(
            [
                {
                    "choices": [
                        {
                            "delta": {"content": "a", "tool_calls": []},
                            "finish_reason": "stop",
                        }
                    ]
                }
            ]
        )
    )
    fake_http = FakeAnthropicHttp().install(monkeypatch)
    fake_http.responses.append(_anthropic_text_frames())
    openai_session = AgentSession(OPENAI_ENTRY, WorkspaceTools(tmp_path))
    minimax_session = AgentSession(ANTHROPIC_ENTRY, WorkspaceTools(tmp_path))
    assert openai_session.adapter.protocol == "openai"
    assert minimax_session.adapter.protocol == "anthropic"
    assert isinstance(_last(openai_session.run_turn("t", "key-openai")), TurnFinished)
    assert isinstance(
        _last(minimax_session.run_turn("t", "key-minimax")), TurnFinished
    )
    openai_request = openai_http.requests[0]
    anthropic_request = fake_http.requests[0]
    assert openai_request.headers["authorization"] == "Bearer key-openai"
    assert str(openai_request.url) == "https://api.example.com/v1/chat/completions"
    assert anthropic_request.headers["authorization"] == "Bearer key-minimax"
    assert str(anthropic_request.url) == "https://api.minimaxi.com/anthropic/v1/messages"
    openai_dump = openai_request.content.decode() + str(openai_request.url)
    assert "key-minimax" not in openai_dump
    assert "key-minimax" not in openai_request.headers["authorization"]
    assert "api.minimaxi.com" not in openai_dump
    anthropic_dump = anthropic_request.content.decode() + str(anthropic_request.url)
    assert "key-openai" not in anthropic_dump
    assert "key-openai" not in anthropic_request.headers["authorization"]


def test_unknown_protocol_rejected(tmp_path):
    entry = ModelEntry(
        id="weird",
        provider="weird",
        protocol="grpc",
        base_url="https://api.example.com",
        model="weird-1",
        api_key_path=Path("/cfg/k.env"),
    )
    with pytest.raises(SnowError) as exc:
        AgentSession(entry, WorkspaceTools(tmp_path))
    assert exc.value.code == "model_protocol_unsupported"


# ---- small helpers for adapter tests ----------------------------------------------


def _run_stream(adapter: Any, tools: list[dict], api_key: str) -> Any:
    history = [adapter.user_message("hi")]
    return adapter.stream(history, tools, api_key)


def _run_all(iterator: Any) -> list:
    async def drive() -> list:
        events = []
        async for event in iterator:
            events.append(event)
        return events

    return asyncio.run(drive())


def _collect_adapter(adapter: Any, tools: list[dict], api_key: str) -> list:
    return _run_all(_run_stream(adapter, tools, api_key))


def _last(iterator: Any) -> Any:
    events = _run_all(iterator)
    assert events, "expected at least one event"
    return events[-1]


# ---- thinking intensity plumbing --------------------------------------------------


def _finish_chunks(text: str = "ok") -> list[dict]:
    return [{"choices": [{"delta": {"content": text, "tool_calls": []}, "finish_reason": "stop"}]}]


def _thinking_entry(
    provider: str = "zhipu",
    model: str = "glm-4.7",
    *,
    reasoning_options: tuple[dict[str, Any], ...] = (),
    thinking_params: dict[str, Any] | str | None = None,
) -> ModelEntry:
    return ModelEntry(
        id=f"{provider}/{model}",
        provider=provider,
        protocol="openai",
        base_url="https://api.example.com/v1",
        model=model,
        api_key_path=Path("/cfg/k.env"),
        reasoning=bool(reasoning_options),
        reasoning_options=reasoning_options,
        thinking_params=thinking_params,
    )


def test_openai_thinking_effort_maps_to_reasoning_effort(
    tmp_path, monkeypatch
):
    fake = FakeAnthropicHttp().install(monkeypatch, "_openai_sdk_client")
    fake.responses.append(_openai_sse(_finish_chunks()))
    adapter = model_adapter.build_adapter(_thinking_entry())
    choice = ThinkingChoice(label="thinking: high", kind="effort", effort="high")
    _run_all(adapter.stream([], _tools_schemas(tmp_path), "key-1", thinking=choice))
    body = _openai_json(fake.requests[0])
    assert body["reasoning_effort"] == "high"


def test_openai_thinking_toggle_alibaba_enable_flag(tmp_path, monkeypatch):
    fake = FakeAnthropicHttp().install(monkeypatch, "_openai_sdk_client")
    fake.responses.append(_openai_sse(_finish_chunks()))
    adapter = model_adapter.build_adapter(_thinking_entry(provider="alibaba", model="qwen3-max"))
    choice = ThinkingChoice(label="thinking: on", kind="toggle", enabled=True)
    _run_all(adapter.stream([], [], "key-1", thinking=choice))
    body = _openai_json(fake.requests[0])
    assert body["enable_thinking"] is True
    assert "thinking" not in body
    assert "reasoning_effort" not in body


def test_openai_thinking_toggle_zhipu_and_deepseek_thinking_type(tmp_path, monkeypatch):
    fake = FakeAnthropicHttp().install(monkeypatch, "_openai_sdk_client")
    fake.responses.extend(_openai_sse(_finish_chunks()) for _ in range(3))

    zhipu_adapter = model_adapter.build_adapter(_thinking_entry(provider="zhipu"))
    _run_all(
        zhipu_adapter.stream(
            [],
            [],
            "key-1",
            thinking=ThinkingChoice(label="thinking: off", kind="toggle", enabled=False),
        )
    )
    deepseek_adapter = model_adapter.build_adapter(
        _thinking_entry(provider="deepseek", model="deepseek-reasoner")
    )
    _run_all(
        deepseek_adapter.stream(
            [],
            [],
            "key-1",
            thinking=ThinkingChoice(label="thinking: on", kind="toggle", enabled=True),
        )
    )
    _run_all(
        deepseek_adapter.stream(
            [],
            [],
            "key-1",
            thinking=ThinkingChoice(label="thinking: off", kind="toggle", enabled=False),
        )
    )
    assert _openai_json(fake.requests[0])["thinking"] == {"type": "disabled"}
    assert "enable_thinking" not in _openai_json(fake.requests[0])
    assert _openai_json(fake.requests[1])["thinking"] == {"type": "enabled"}
    assert "enable_thinking" not in _openai_json(fake.requests[1])
    assert _openai_json(fake.requests[2])["thinking"] == {"type": "disabled"}


def test_openai_thinking_budget_alibaba_extra_body(tmp_path, monkeypatch):
    fake = FakeAnthropicHttp().install(monkeypatch, "_openai_sdk_client")
    fake.responses.append(_openai_sse(_finish_chunks()))
    adapter = model_adapter.build_adapter(_thinking_entry(provider="alibaba", model="qwen3-max"))
    choice = ThinkingChoice(label="thinking: 8192 tokens", kind="budget", budget_tokens=8192)
    _run_all(adapter.stream([], [], "key-1", thinking=choice))
    body = _openai_json(fake.requests[0])
    assert body["thinking_budget"] == 8192


def test_five_providers_thinking_matrix_matches_official_docs(tmp_path, monkeypatch):
    """Acceptance #1: zhipu / alibaba / deepseek / minimax / kimi parameter shapes."""
    fake = FakeAnthropicHttp().install(monkeypatch, "_openai_sdk_client")

    def send(entry: ModelEntry, choice: ThinkingChoice) -> dict[str, Any]:
        fake.responses.append(_openai_sse(_finish_chunks()))
        adapter = model_adapter.build_adapter(entry)
        _run_all(adapter.stream([], [], "key-1", thinking=choice))
        return _openai_json(fake.requests[-1])

    # 1. zhipu GLM: thinking:{type:enabled|disabled} + reasoning_effort
    zhipu = _thinking_entry(
        provider="zhipu",
        model="glm-5.2",
        reasoning_options=(
            {"type": "toggle"},
            {"type": "effort", "values": ["low", "high"]},
        ),
    )
    zhipu_choices = {c.label: c for c in thinking_choices(zhipu)}
    assert send(zhipu, zhipu_choices["thinking: on"])["thinking"] == {"type": "enabled"}
    assert send(zhipu, zhipu_choices["thinking: off"])["thinking"] == {"type": "disabled"}
    assert send(zhipu, zhipu_choices["thinking: high"])["reasoning_effort"] == "high"

    # 2. alibaba Qwen: enable_thinking + thinking_budget
    alibaba = _thinking_entry(
        provider="alibaba",
        model="qwen3-235b",
        reasoning_options=(
            {"type": "toggle"},
            {"type": "budget_tokens", "min": 2048},
        ),
    )
    alibaba_choices = {c.label: c for c in thinking_choices(alibaba)}
    body_on = send(alibaba, alibaba_choices["thinking: on"])
    assert body_on["enable_thinking"] is True and "thinking" not in body_on
    body_off = send(alibaba, alibaba_choices["thinking: off"])
    assert body_off["enable_thinking"] is False and "thinking" not in body_off
    body_budget = send(alibaba, alibaba_choices["thinking: 4096 tokens"])
    assert body_budget["thinking_budget"] == 4096

    # 3. deepseek: thinking:{type:enabled|disabled} + reasoning_effort
    deepseek = _thinking_entry(
        provider="deepseek",
        model="deepseek-reasoner",
        reasoning_options=(
            {"type": "toggle"},
            {"type": "effort", "values": ["low", "high"]},
        ),
    )
    deepseek_choices = {c.label: c for c in thinking_choices(deepseek)}
    body_ds_on = send(deepseek, deepseek_choices["thinking: on"])
    assert body_ds_on["thinking"] == {"type": "enabled"}
    assert "enable_thinking" not in body_ds_on
    body_ds_off = send(deepseek, deepseek_choices["thinking: off"])
    assert body_ds_off["thinking"] == {"type": "disabled"}
    assert send(deepseek, deepseek_choices["thinking: low"])["reasoning_effort"] == "low"

    # 4. minimax: thinking:{type:adaptive|disabled} + reasoning_effort
    minimax = _thinking_entry(
        provider="minimax",
        model="MiniMax-M3.1",
        reasoning_options=(
            {"type": "toggle"},
            {"type": "effort", "values": ["medium", "high"]},
        ),
    )
    minimax_choices = {c.label: c for c in thinking_choices(minimax)}
    body_mm_on = send(minimax, minimax_choices["thinking: on"])
    assert body_mm_on["thinking"] == {"type": "adaptive"}
    assert "enable_thinking" not in body_mm_on
    body_mm_off = send(minimax, minimax_choices["thinking: off"])
    assert body_mm_off["thinking"] == {"type": "disabled"}
    assert send(minimax, minimax_choices["thinking: high"])["reasoning_effort"] == "high"

    # 5. moonshot kimi: reasoning always on, only reasoning_effort (no enable_thinking/thinking)
    kimi = _thinking_entry(
        provider="kimi",
        model="kimi-k2.5",
        reasoning_options=(
            {"type": "toggle"},
            {"type": "effort", "values": ["low", "high"]},
        ),
    )
    kimi_choices = {c.label: c for c in thinking_choices(kimi)}
    body_kimi_effort = send(kimi, kimi_choices["thinking: high"])
    assert body_kimi_effort["reasoning_effort"] == "high"
    body_kimi_toggle = send(kimi, kimi_choices["thinking: on"])
    assert "enable_thinking" not in body_kimi_toggle
    assert "thinking" not in body_kimi_toggle


def test_fictional_enable_thinking_provider_added_by_mapping_data_only(
    tmp_path, monkeypatch
):
    """Acceptance #1: onboarding a fictional provider purely by adding mapping data."""
    fake = FakeAnthropicHttp().install(monkeypatch, "_openai_sdk_client")
    fictional = _thinking_entry(
        provider="fictional-qwen-cloud",
        model="fq-1",
        reasoning_options=({"type": "toggle"}, {"type": "budget_tokens", "min": 2048}),
    )
    toggle_on = ThinkingChoice(label="thinking: on", kind="toggle", enabled=True)
    budget_choice = ThinkingChoice(
        label="thinking: 4096 tokens", kind="budget", budget_tokens=4096
    )

    # Before adding mapping data: unmapped provider falls back to passthrough (zero vendor flags).
    fake.responses.append(_openai_sse(_finish_chunks()))
    adapter = model_adapter.build_adapter(fictional)
    _run_all(adapter.stream([], [], "key-1", thinking=toggle_on))
    unmapped_body = _openai_json(fake.requests[-1])
    assert "enable_thinking" not in unmapped_body

    # Add only mapping data (no code change) binding the fictional provider to enable_thinking.
    custom_table = copy.deepcopy(model_adapter.load_thinking_mappings())
    custom_table["providers"]["fictional-qwen-cloud"] = "enable_thinking"
    monkeypatch.setattr(model_thinking, "_CACHED_THINKING_MAPPINGS", custom_table)

    fake.responses.append(_openai_sse(_finish_chunks()))
    fake.responses.append(_openai_sse(_finish_chunks()))
    _run_all(adapter.stream([], [], "key-1", thinking=toggle_on))
    _run_all(adapter.stream([], [], "key-1", thinking=budget_choice))
    assert _openai_json(fake.requests[-2])["enable_thinking"] is True
    assert _openai_json(fake.requests[-1])["thinking_budget"] == 4096


def test_models_yaml_user_thinking_params_override_changes_wire_names(
    tmp_path, monkeypatch
):
    """Acceptance #1: models.yaml thinking_params overrides change emitted parameter names."""
    yaml_text = """\
providers:
  - id: zhipu
    protocol: openai
    base_url: https://open.bigmodel.cn/api/paas/v4
    api_key: secret-1
    thinking_params:
      toggle:
        param: custom_provider_thinking.state
        "on": active
        "off": inactive
      effort: custom_provider_effort
    models:
      - id: glm-4.7
        reasoning: true
        reasoning_options:
          - type: toggle
          - type: effort
            values: [low, high]
      - id: glm-5.2
        reasoning: true
        reasoning_options:
          - type: toggle
        thinking_params:
          toggle: model_level_thinking_flag
"""
    cfg_path = tmp_path / "models.yaml"
    cfg_path.write_text(yaml_text, encoding="utf-8")
    config = load_models_config(cfg_path)
    glm47, glm52 = config.entries

    fake = FakeAnthropicHttp().install(monkeypatch, "_openai_sdk_client")
    fake.responses.extend(_openai_sse(_finish_chunks()) for _ in range(3))

    adapter47 = model_adapter.build_adapter(glm47)
    _run_all(
        adapter47.stream(
            [],
            [],
            "secret-1",
            thinking=ThinkingChoice(label="thinking: on", kind="toggle", enabled=True),
        )
    )
    _run_all(
        adapter47.stream(
            [],
            [],
            "secret-1",
            thinking=ThinkingChoice(label="thinking: high", kind="effort", effort="high"),
        )
    )
    adapter52 = model_adapter.build_adapter(glm52)
    _run_all(
        adapter52.stream(
            [],
            [],
            "secret-1",
            thinking=ThinkingChoice(label="thinking: on", kind="toggle", enabled=True),
        )
    )

    body1 = _openai_json(fake.requests[0])
    assert body1["custom_provider_thinking"] == {"state": "active"}
    assert "thinking" not in body1
    body2 = _openai_json(fake.requests[1])
    assert body2["custom_provider_effort"] == "high"
    assert "reasoning_effort" not in body2
    body3 = _openai_json(fake.requests[2])
    assert body3["model_level_thinking_flag"] is True
    assert "custom_provider_thinking" not in body3


def test_openai_explicit_thinking_overrides_luna_default(tmp_path, monkeypatch):
    from snow_agent.core.agent_models import ThinkingChoice

    fake = FakeAnthropicHttp().install(monkeypatch, "_openai_sdk_client")
    fake.responses.append(_openai_sse(_finish_chunks()))
    adapter = model_adapter.build_adapter(OPENAI_ENTRY)  # gpt-6-luna
    choice = ThinkingChoice(label="thinking: low", kind="effort", effort="low")
    _run_all(adapter.stream([], _tools_schemas(tmp_path), "key-1", thinking=choice))
    body = _openai_json(fake.requests[0])
    assert body["reasoning_effort"] == "low"  # not the legacy "none"


def test_anthropic_custom_effort_reaches_output_config(monkeypatch):
    from snow_agent.core.agent_models import select_reasoning

    fake = FakeAnthropicHttp().install(monkeypatch)
    fake.responses.append(_anthropic_text_frames())
    entry = replace(
        ANTHROPIC_ENTRY, provider="relay", reasoning_options=({"type": "manual_effort"},),
    )
    adapter = model_adapter.build_adapter(entry)
    _run_all(adapter.stream([], [], "key-1", thinking=select_reasoning(entry, "high")))
    assert json.loads(fake.requests[0].content)["output_config"] == {"effort": "high"}


def test_anthropic_thinking_budget_body(tmp_path, monkeypatch):
    from snow_agent.core.agent_models import ThinkingChoice

    fake = FakeAnthropicHttp().install(monkeypatch)
    fake.responses.append(_anthropic_text_frames())
    adapter = model_adapter.build_adapter(ANTHROPIC_ENTRY)
    choice = ThinkingChoice(label="thinking: 8192 tokens", kind="budget", budget_tokens=8192)
    _run_all(adapter.stream([], [], "key-1", thinking=choice))
    body = json.loads(fake.requests[0].content)
    assert body["thinking"] == {"type": "enabled", "budget_tokens": 8192}


def test_anthropic_thinking_toggle_off_sends_nothing(tmp_path, monkeypatch):
    from snow_agent.core.agent_models import ThinkingChoice

    fake = FakeAnthropicHttp().install(monkeypatch)
    fake.responses.append(_anthropic_text_frames())
    adapter = model_adapter.build_adapter(ANTHROPIC_ENTRY)
    choice = ThinkingChoice(label="thinking: off", kind="toggle", enabled=False)
    _run_all(adapter.stream([], [], "key-1", thinking=choice))
    body = json.loads(fake.requests[0].content)
    assert "thinking" not in body


def test_session_passes_thinking_to_adapter_stream(tmp_path):
    from snow_agent.core.agent_models import ThinkingChoice

    choice = ThinkingChoice(label="thinking: high", kind="effort", effort="high")
    entry = _thinking_entry()
    tools = WorkspaceTools(tmp_path)
    session = AgentSession(entry, tools, thinking=choice)
    assert session.thinking == choice

    class ProbingAdapter(FakeAdapter):
        def __init__(self, script):
            super().__init__(script)
            self.thinkings = []

        async def stream(self, history, tools, api_key, *, thinking=None):
            self.thinkings.append(thinking)
            async for event in super().stream(history, tools, api_key, thinking=thinking):
                yield event

    session._adapter = ProbingAdapter(
        [AssistantDone({"role": "assistant", "content": "ok"}), StreamDone()]
    )
    asyncio.run(_consume_turn(session))
    assert session._adapter.thinkings == [choice]


async def _consume_turn(session: AgentSession) -> None:
    async for _event in session.run_turn("hi", "key-1"):
        pass


# ---- neutral history and cross-model / cross-protocol switching ----------------


def test_session_same_protocol_switch_preserves_full_context(
    tmp_path, monkeypatch
):
    """Acceptance #3: switching models within the same protocol keeps user/assistant/tool turns."""
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / "secret.md").write_text("code=ORION", encoding="utf-8")

    openai_http = FakeAnthropicHttp().install(monkeypatch, "_openai_sdk_client")
    # Turn 1 on model A: tool call Read("notes/secret.md") -> answer "Noted ORION."
    openai_http.responses.append(
        _openai_sse(
            [
                {
                    "choices": [
                        {
                            "delta": {
                                "content": None,
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_read_1",
                                        "function": {
                                            "name": "Read",
                                            "arguments": '{"file_path":"notes/secret.md"}',
                                        },
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                }
            ]
        )
    )
    openai_http.responses.append(_openai_sse(_finish_chunks("Noted ORION.")))
    # Turn 2 on model B (same protocol): references prior turn
    openai_http.responses.append(_openai_sse(_finish_chunks("The code was ORION.")))

    model_a = _thinking_entry(provider="zhipu", model="glm-4.7")
    model_b = _thinking_entry(provider="deepseek", model="deepseek-reasoner")
    session = AgentSession(model_a, WorkspaceTools(tmp_path))

    events1 = _collect(session, "Read notes/secret.md and remember the code", "key-a")
    assert isinstance(events1[-1], TurnFinished)
    assert events1[-1].reply == "Noted ORION."
    assert session.history_len == 4

    # Switch to model B with thinking toggle ON
    toggle_on = ThinkingChoice(label="thinking: on", kind="toggle", enabled=True)
    session.switch_model(model_b, thinking=toggle_on)
    assert session.entry == model_b
    assert session.thinking == toggle_on
    assert session.history_len == 4

    events2 = _collect(session, "What code did you just read?", "key-b")
    assert isinstance(events2[-1], TurnFinished)
    assert events2[-1].reply == "The code was ORION."
    assert session.history_len == 6

    third_req_body = _openai_json(openai_http.requests[2])
    assert third_req_body["model"] == "deepseek-reasoner"
    assert third_req_body["thinking"] == {"type": "enabled"}
    sent_messages = third_req_body["messages"]
    assert [m["role"] for m in sent_messages] == [
        "user",
        "assistant",
        "tool",
        "assistant",
        "user",
    ]
    assert sent_messages[0]["content"] == "Read notes/secret.md and remember the code"
    assert sent_messages[1]["tool_calls"][0]["id"] == "call_read_1"
    assert "code=ORION" in sent_messages[2]["content"]
    assert sent_messages[3]["content"] == "Noted ORION."
    assert sent_messages[4]["content"] == "What code did you just read?"


def test_session_cross_protocol_switch_with_thinking_and_tools(
    tmp_path, monkeypatch
):
    """Acceptance #3: Anthropic (thinking + redacted_thinking + tool) -> OpenAI -> Anthropic."""
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / "a.md").write_text("alpha", encoding="utf-8")

    openai_http = FakeAnthropicHttp().install(monkeypatch, "_openai_sdk_client")
    anthropic_http = FakeAnthropicHttp().install(monkeypatch, "_anthropic_sdk_client")

    # Turn 1 on Anthropic: thinking + redacted_thinking + tool_use(Glob) -> tool_result -> text
    turn1_round1 = [
        _sse(
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "thinking", "thinking": ""},
            }
        ),
        _sse(
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "plan glob"},
            }
        ),
        _sse(
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "signature_delta", "signature": "sig-anth-1"},
            }
        ),
        _sse({"type": "content_block_stop", "index": 0}),
        _sse(
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {
                    "type": "redacted_thinking",
                    "data": "opaque-cipher-xyz",
                },
            }
        ),
        _sse({"type": "content_block_stop", "index": 1}),
        _sse(
            {
                "type": "content_block_start",
                "index": 2,
                "content_block": {
                    "type": "tool_use",
                    "id": "toolu_glob_1",
                    "name": "Glob",
                    "input": {},
                },
            }
        ),
        _sse(
            {
                "type": "content_block_delta",
                "index": 2,
                "delta": {
                    "type": "input_json_delta",
                    "partial_json": '{"pattern":"notes/*.md"}',
                },
            }
        ),
        _sse({"type": "content_block_stop", "index": 2}),
        _sse({"type": "message_stop"}),
    ]
    anthropic_http.responses.append(turn1_round1)
    anthropic_http.responses.append(_anthropic_text_frames())  # replies "hi"

    session = AgentSession(ANTHROPIC_ENTRY, WorkspaceTools(tmp_path))
    events1 = _collect(session, "Find markdown files", "key-anth")
    assert isinstance(events1[-1], TurnFinished)
    assert events1[-1].reply == "hi"

    # Switch from Anthropic to OpenAI: text and tool calls survive; thinking is omitted on wire.
    session.switch_model(OPENAI_ENTRY)
    openai_http.responses.append(_openai_sse(_finish_chunks("OpenAI follow-up answer")))
    events2 = _collect(session, "Summarize what you found", "key-oa")
    assert isinstance(events2[-1], TurnFinished)
    assert events2[-1].reply == "OpenAI follow-up answer"

    oa_messages = _openai_json(openai_http.requests[0])["messages"]
    assert [m["role"] for m in oa_messages] == [
        "user",
        "assistant",
        "tool",
        "assistant",
        "user",
    ]
    assert oa_messages[1]["tool_calls"][0]["id"] == "toolu_glob_1"
    assert oa_messages[2]["tool_call_id"] == "toolu_glob_1"
    assert "notes/a.md" in oa_messages[2]["content"]
    assert oa_messages[3]["content"] == "hi"
    assert oa_messages[4]["content"] == "Summarize what you found"

    # Switch back to Anthropic: opaque thinking & redacted_thinking from Turn 1 remain intact.
    session.switch_model(ANTHROPIC_ENTRY)
    anthropic_http.responses.append(_anthropic_text_frames())
    events3 = _collect(session, "Continue in Anthropic", "key-anth")
    assert isinstance(events3[-1], TurnFinished)

    anth_messages = json.loads(anthropic_http.requests[-1].content)["messages"]
    first_assistant_blocks = anth_messages[1]["content"]
    assert first_assistant_blocks[0] == {
        "type": "thinking",
        "thinking": "plan glob",
        "signature": "sig-anth-1",
    }
    assert first_assistant_blocks[1] == {
        "type": "redacted_thinking",
        "data": "opaque-cipher-xyz",
    }
    assert first_assistant_blocks[2]["type"] == "tool_use"
    assert anth_messages[3]["content"] == [{"type": "text", "text": "hi"}]
    assert anth_messages[5]["content"] == [
        {"type": "text", "text": "OpenAI follow-up answer"}
    ]



# ---- mid-turn steer at safe step boundaries ---------------------------------------


def _enqueue_during_tool(
    session: AgentSession,
    tools: WorkspaceTools,
    monkeypatch: pytest.MonkeyPatch,
    *items: tuple[str, str],
) -> None:
    """Enqueue inbox items when the first tool executes (worker thread)."""
    original = tools.execute
    armed = {"first": True}

    def execute(name: str, params: dict) -> dict:
        if armed["first"]:
            armed["first"] = False
            for text, delivery in items:
                session.inbox.enqueue(text, delivery=delivery)  # type: ignore[arg-type]
        return original(name, params)

    monkeypatch.setattr(tools, "execute", execute)


def test_steer_injected_after_tool_batch_pairing(tmp_path, monkeypatch):
    """Boundary 1: both tool results are paired before the steer joins."""
    first = _glob_call("call_1")
    second = AdapterToolCall(
        call_id="call_2", name="Write", arguments={"file_path": "out/x.md", "content": "x"}
    )
    (tmp_path / "out").mkdir()
    session, fake, tools = _make_session(
        tmp_path,
        monkeypatch,
        [_tool_request(first, second), _final("adjusted")],
    )
    _enqueue_during_tool(
        session, tools, monkeypatch, ("focus on notes/", "steer"), ("later task", "queue")
    )
    events = _collect(session)
    finished = [event for event in events if isinstance(event, ToolCallFinished)]
    assert {event.call_id for event in finished} == {"call_1", "call_2"}
    steer_index = next(i for i, e in enumerate(events) if isinstance(e, SteerInjected))
    assert events.index(finished[-1]) < steer_index
    assert [type(event) for event in events[steer_index:]] == [
        SteerInjected,
        TextDelta,
        TurnFinished,
    ]
    injected = events[steer_index]
    assert injected.texts == ("focus on notes/",)
    assert injected.items[0].delivery == "steer"
    # Second request history: user, assistant(2 calls), tool, tool, user(steer).
    second_request = fake.requests[1]["history"]
    assert [message["role"] for message in second_request] == [
        "user",
        "assistant",
        "tool",
        "tool",
        "user",
    ]
    assert second_request[4]["content"] == "focus on notes/"
    assert second_request[2]["tool_call_id"] == "call_1"
    assert second_request[3]["tool_call_id"] == "call_2"
    # The queue item was never injected mid-turn.
    assert [item.text for item in session.inbox.pending_queues] == ["later task"]
    assert not session.inbox.has_steers


def test_boundary_one_merges_pending_steers_into_one_event(tmp_path, monkeypatch):
    """Every steer waiting at one boundary drains together, in FIFO order."""
    glob = _glob_call("call_1")
    session, _fake, tools = _make_session(
        tmp_path, monkeypatch, [_tool_request(glob), _final("done")]
    )
    _enqueue_during_tool(
        session,
        tools,
        monkeypatch,
        ("steer one", "steer"),
        ("steer two", "steer"),
    )
    events = _collect(session)
    injected = [event for event in events if isinstance(event, SteerInjected)]
    assert len(injected) == 1
    assert injected[0].texts == ("steer one", "steer two")


def test_steer_replaces_streaming_reply_without_running_proposed_tools(tmp_path, monkeypatch):
    session, fake, _tools = _make_session(tmp_path, monkeypatch, [])
    waiting = asyncio.Event()
    closed = asyncio.Event()

    async def first_stream() -> Any:
        try:
            yield AdapterTextDelta("unfinished reply")
            yield _glob_call("proposed_call")
            waiting.set()
            await asyncio.Future()
        finally:
            closed.set()

    fake.script = [first_stream, _final("adjusted")]

    async def drive() -> list:
        async def collect() -> list:
            return [event async for event in session.run_turn("task", "key-1")]

        turn = asyncio.create_task(collect())
        try:
            await asyncio.wait_for(waiting.wait(), timeout=5)
            session.inbox.enqueue("pivot", "steer")
            return await asyncio.wait_for(turn, timeout=5)
        finally:
            if not turn.done():
                turn.cancel()
                await asyncio.gather(turn, return_exceptions=True)

    events = [event for event in asyncio.run(drive()) if not isinstance(event, UsageUpdated)]
    assert closed.is_set()
    assert [type(event) for event in events] == [TextDelta, SteerInjected, TextDelta, TurnFinished]
    assert events[1].texts == ("pivot",)
    assert [message["content"] for message in fake.requests[1]["history"]] == ["task", "pivot"]
    step = session.conversation_history[-1].request_metrics
    assert step.request_no == 1 and step.tool_call_count == 0


def test_steer_injected_after_tool_free_response(tmp_path, monkeypatch):
    """Boundary 2: a tool-free response continues instead of finishing."""
    session, fake, _tools = _make_session(tmp_path, monkeypatch, [])

    def first_stream() -> Any:
        async def gen() -> Any:
            yield AdapterTextDelta("step one")
            session.inbox.enqueue("now pivot", delivery="steer")
            yield AssistantDone(_assistant(text="step one"))
            yield StreamDone()

        return gen()

    fake.script = [first_stream, _final("final answer")]
    events = _collect(session)
    assert [type(event) for event in events] == [
        TextDelta,
        SteerInjected,
        TextDelta,
        TurnFinished,
    ]
    assert events[3].reply == "final answer"
    second_request = fake.requests[1]["history"]
    assert [message["role"] for message in second_request] == ["user", "assistant", "user"]
    assert second_request[1]["content"] == "step one"
    assert second_request[2]["content"] == "now pivot"
    assert session.history_len == 4  # user + assistant + steer + final assistant


def test_steer_and_cancel_race_keeps_pending_and_restores(tmp_path, monkeypatch):
    """A steer arriving during a tool call is never injected once cancel wins."""
    glob = _glob_call("call_1")
    session, fake, tools = _make_session(
        tmp_path, monkeypatch, [_tool_request(glob), _final("unused")]
    )
    _enqueue_during_tool(session, tools, monkeypatch, ("mid-tool steer", "steer"))

    async def cancel_after_first_call() -> list:
        collected = []
        async for event in session.run_turn("task", "key-1"):
            if isinstance(event, UsageUpdated):
                continue
            collected.append(event)
            if isinstance(event, ToolCallFinished):
                session.cancel()
        return collected

    events = asyncio.run(cancel_after_first_call())
    assert [type(event) for event in events] == [ToolCallStarted, ToolCallFinished, TurnCancelled]
    assert events[-1].rolled_back_steers == ()
    # The steer stays pending; the history rolled back to the clean snapshot.
    assert [item.text for item in session.inbox.pending_steers] == ["mid-tool steer"]
    assert session.history_len == 0
    assert len(fake.requests) == 1


def test_rollback_reports_injected_steers_on_cancel(tmp_path, monkeypatch):
    """A steer injected at boundary 1 rolls back with a later cancellation."""
    glob = _glob_call("call_1")
    session, fake, tools = _make_session(
        tmp_path,
        monkeypatch,
        [_tool_request(glob), _final("partial second")],
    )
    _enqueue_during_tool(session, tools, monkeypatch, ("steer one", "steer"))

    async def drive() -> list:
        collected = []
        async for event in session.run_turn("task", "key-1"):
            if isinstance(event, UsageUpdated):
                continue
            collected.append(event)
            if isinstance(event, TextDelta) and event.text == "partial second":
                session.inbox.enqueue("steer two", delivery="steer")
                session.cancel()
        return collected

    events = asyncio.run(drive())
    assert [type(event) for event in events] == [
        ToolCallStarted,
        ToolCallFinished,
        SteerInjected,
        TextDelta,
        TurnCancelled,
    ]
    assert events[-1].rolled_back_steers == events[2].items
    assert events[-1].rolled_back_steers[0].text == "steer one"
    # Zero history trace: no half-paired tool calls, no injected steer left.
    assert session.history_len == 0
    assert session.history == ()
    # The steer submitted during the second request is untouched.
    assert [item.text for item in session.inbox.pending_steers] == ["steer two"]


def test_rollback_reports_injected_steers_on_failure(tmp_path, monkeypatch):
    """A steer injected at boundary 1 rolls back with a later model failure."""
    glob = _glob_call("call_1")
    session, fake, tools = _make_session(
        tmp_path,
        monkeypatch,
        [_tool_request(glob), SnowError("model_auth_failed", "rejected")],
    )
    _enqueue_during_tool(session, tools, monkeypatch, ("steer one", "steer"))
    events = _collect(session)
    assert isinstance(events[-1], TurnFailed)
    assert events[-1].code == "model_auth_failed"
    assert events[-1].rolled_back_steers == events[2].items
    assert session.history_len == 0
    assert not session.inbox.has_steers


def test_anthropic_encoding_merges_steer_after_tool_results(tmp_path):
    """Boundary 1 shape: tool_result blocks strictly before the steer texts."""
    adapter = model_adapter.build_adapter(ANTHROPIC_ENTRY)
    history = [
        neutral_user_message("start task"),
        NeutralMessage(
            role="assistant",
            parts=(
                ToolCallPart(
                    call_id="toolu_1",
                    name="Read",
                    arguments={"file_path": "a.md"},
                    raw_args=json.dumps({"file_path": "a.md"}),
                ),
            ),
        ),
        NeutralMessage(
            role="tool",
            parts=(ToolResultPart(call_id="toolu_1", name="Read", content='{"ok": true}'),),
        ),
        neutral_user_message("steer 1"),
        neutral_user_message("steer 2"),
    ]
    encoded = adapter.encode_history(history)
    assert [message["role"] for message in encoded] == ["user", "assistant", "user"]
    blocks = encoded[2]["content"]
    assert [block["type"] for block in blocks] == ["tool_result", "text", "text"]
    assert blocks[0]["tool_use_id"] == "toolu_1"
    assert [block["text"] for block in blocks[1:]] == ["steer 1", "steer 2"]


def test_anthropic_encoding_merges_steer_after_text_answer(tmp_path):
    """Boundary 2 shape: one user message after the assistant text answer."""
    adapter = model_adapter.build_adapter(ANTHROPIC_ENTRY)
    history = [
        neutral_user_message("start task"),
        NeutralMessage(role="assistant", parts=(TextPart(text="step one"),)),
        neutral_user_message("steer 1"),
        neutral_user_message("steer 2"),
    ]
    encoded = adapter.encode_history(history)
    assert [message["role"] for message in encoded] == ["user", "assistant", "user"]
    assert encoded[2]["content"] == [
        {"type": "text", "text": "steer 1"},
        {"type": "text", "text": "steer 2"},
    ]


def test_steer_logs_never_carry_message_text(tmp_path, monkeypatch):
    """Diagnostics logs record counts only; steer text never reaches them."""
    import logging as _logging

    records: list[_logging.LogRecord] = []

    class _Capture(_logging.Handler):
        def emit(self, record: _logging.LogRecord) -> None:
            records.append(record)

    glob = _glob_call("call_1")
    session, fake, tools = _make_session(
        tmp_path, monkeypatch, [_tool_request(glob), _final("done")]
    )
    _enqueue_during_tool(session, tools, monkeypatch, ("SECRET-STEER-BODY", "steer"))
    logger = _logging.getLogger("snow_agent")
    handler = _Capture()
    old_level = logger.level
    logger.setLevel(_logging.INFO)
    logger.addHandler(handler)
    try:
        events = _collect(session)
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)
    assert any(isinstance(event, SteerInjected) for event in events)
    log_text = "\n".join(record.getMessage() for record in records)
    assert log_text.strip()  # diagnostics were on and produced records
    # The steer text rides the model request history, never the log stream.
    wire_history = [
        {key: value for key, value in message.items() if key != "parts"}
        for message in fake.requests[1]["history"]
    ]
    assert "SECRET-STEER-BODY" in json.dumps(wire_history)
    assert "SECRET-STEER-BODY" not in log_text


def _limited(kind: str = "minute") -> ModelLimitError:
    return ModelLimitError(LimitSignal(kind), OPENAI_ENTRY, 429)


def _recovery_clock(monkeypatch, waits: list[float], hold: list[bool]) -> None:
    """Replace the deadline clock: a held wait never ends, an unheld one at once.

    The real wait still races the session's inbox, so a steer ends a held wait.
    """

    async def clock(retry_at: float, cancel: asyncio.Event) -> None:
        waits.append(retry_at)
        if hold[len(waits) - 1]:
            await cancel.wait()

    monkeypatch.setattr(agent_recovery, "_wait_until", clock)


async def _drive_recovery(
    session: AgentSession, saved: list[Any], steers: list[str]
) -> list:
    """Collect a turn, submitting the next steer whenever a wait is announced."""
    collected = []
    stream = session.run_turn("task", "key-1", save_recovery=saved.append)
    async for event in stream:
        if isinstance(event, UsageUpdated):
            continue
        collected.append(event)
        if (
            steers
            and isinstance(event, ModelRecoveryWait)
            and event.recovery is not None
        ):
            session.inbox.enqueue(steers.pop(0), delivery="steer")
    return collected


def test_steer_ends_the_recovery_wait_and_its_failed_probe_keeps_the_wait(
    tmp_path, monkeypatch
):
    """A steer retries at once with it; the same limit re-arms the same wait."""
    session, fake, _tools = _make_session(
        tmp_path, monkeypatch, [_limited(), _limited(), _final("done")]
    )
    waits: list[float] = []
    _recovery_clock(monkeypatch, waits, [True, True])
    saved: list[Any] = []

    events = asyncio.run(_drive_recovery(session, saved, ["steer one", "steer two"]))
    assert [type(event) for event in events] == [
        ModelRecoveryWait, ModelRecoveryWait, SteerInjected,
        ModelRecoveryWait, ModelRecoveryWait, SteerInjected,
        TextDelta, TurnFinished,
    ]
    assert [event.texts for event in events if isinstance(event, SteerInjected)] == [
        ("steer one",), ("steer two",)
    ]
    assert [message["content"] for message in fake.requests[1]["history"]] == [
        "task", "steer one"
    ]
    assert [message["content"] for message in fake.requests[2]["history"]] == [
        "task", "steer one", "steer two"
    ]
    # Both waits share one deadline and the probes spent no automatic retry.
    assert len(waits) == 2 and waits[0] == waits[1]
    assert {item.recovery.short_attempts for item in saved} == {1}
    assert {item.recovery.retry_at for item in saved} == {waits[0]}
    assert [message["content"] for message in saved[-1].messages] == [
        "task", "steer one", "steer two"
    ]


def test_probe_reaching_a_kept_wait_still_spends_the_retry_budget(tmp_path, monkeypatch):
    session, _fake, _tools = _make_session(
        tmp_path, monkeypatch, [_limited(), _limited(), _limited(), _final("done")]
    )
    waits: list[float] = []
    _recovery_clock(monkeypatch, waits, [True, False, False])
    saved: list[Any] = []

    events = asyncio.run(_drive_recovery(session, saved, ["only steer"]))
    assert isinstance(events[-1], TurnFinished)
    assert len(waits) == 3 and waits[0] == waits[1] < waits[2]
    # first schedule, the steer's boundary, then the probe that reached the wait
    assert [item.recovery.short_attempts for item in saved] == [1, 1, 2]


def test_paused_request_resumes_with_a_waiting_steer_before_its_deadline(tmp_path, monkeypatch):
    waits: list[float] = []
    _recovery_clock(monkeypatch, waits, [True])
    pending = PendingRequest(
        Recovery("unknown", time.time() + 3600), (neutral_user_message("original task"),),
        (), "original task", "auto",
    )

    async def drive(session: AgentSession, saved: list) -> list:
        stream = session.run_turn(
            "original task", "key-1", pending=pending, save_recovery=saved.append
        )
        return [event async for event in stream if not isinstance(event, UsageUpdated)]

    session, fake, _tools = _make_session(tmp_path, monkeypatch, [_final("done")])
    session.inbox.enqueue("go on", delivery="steer")
    events = asyncio.run(drive(session, []))
    assert [type(event) for event in events] == [SteerInjected, TextDelta, TurnFinished]
    assert waits == []  # the deadline never delayed the steered request
    assert [message["content"] for message in fake.requests[0]["history"]] == [
        "original task", "go on"
    ]

    # Without a steer the same request still waits for its deadline.
    session, _fake, _tools = _make_session(tmp_path, monkeypatch, [_final("done")])

    async def stalled() -> None:
        turn = asyncio.create_task(drive(session, []))
        try:
            async def until_waiting() -> None:
                while not waits:
                    await asyncio.sleep(0)

            await asyncio.wait_for(until_waiting(), timeout=5)
            await asyncio.sleep(0)
            assert not turn.done()
        finally:
            turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)

    asyncio.run(stalled())


# ---- loop session id (OpenCode session header) --------------------------------


def test_loop_session_id_generated_and_stable_across_model_switch(tmp_path, monkeypatch):
    built: list[str | None] = []
    real_build = agent_loop.build_adapter

    def factory(entry, session_id=None):
        built.append(session_id)
        return real_build(entry, session_id)

    monkeypatch.setattr(agent_loop, "build_adapter", factory)
    session = AgentSession(OPENAI_ENTRY, WorkspaceTools(tmp_path))
    assert re.fullmatch(r"s-[0-9a-f]{16}", session.adapter.session_id)
    session.switch_model(OPENAI_ENTRY)
    assert built == [session.adapter.session_id, session.adapter.session_id]


def test_loop_session_uses_persisted_id(tmp_path):
    session = AgentSession(OPENAI_ENTRY, WorkspaceTools(tmp_path), session_id="s-persisted01")
    assert session.adapter.session_id == "s-persisted01"


def test_turn_files_merge_tools_by_first_change_and_reset_between_turns(tmp_path, monkeypatch):
    (tmp_path / "old").write_bytes(b"original")
    create = AdapterToolCall(
        "c1",
        "Bash",
        {
            "command": shell_command(
                "printf one > z",
                "Set-Content -NoNewline -Encoding ascii z one",
            )
        },
    )
    write = AdapterToolCall("c2", "Write", {"file_path": "a", "content": "a"})
    edit = AdapterToolCall("c3", "Edit", {
        "file_path": "z", "old_string": "one", "new_string": "two",
    })
    shell = AdapterToolCall(
        "c4",
        "Bash",
        {
            "command": shell_command(
                "printf b >> a; printf replaced > old",
                "Add-Content -NoNewline -Encoding ascii a b; Set-Content -NoNewline -Encoding ascii old replaced",
            )
        },
    )
    again = AdapterToolCall("c5", "Write", {"file_path": "a", "content": "again"})
    session, _, _ = _make_session(tmp_path, monkeypatch, [
        _tool_request(create), _tool_request(write), _tool_request(edit), _tool_request(shell),
        _final("one"),
        _tool_request(again), _final("two"),
        _tool_request(again), _final("same"),
    ])
    assert _collect(session)[-1].files == (
        FileChange("z", "created"), FileChange("a", "created"), FileChange("old", "modified"),
    )
    assert _collect(session)[-1].files == (FileChange("a", "modified"),)
    assert _collect(session)[-1].files == ()


def test_workspace_files_filter_ignored_git_symlinks_and_transient_changes(tmp_path, monkeypatch):
    root = tmp_path / "ws"
    (root / ".git/info").mkdir(parents=True)
    (root / ".git/info/exclude").write_text("excluded\n")
    (root / ".gitignore").write_text("build/\n*.log\n")
    (root / "link").symlink_to(tmp_path, target_is_directory=True)
    (root / "alias").symlink_to(tmp_path / "external")
    (root / "keep").write_bytes(b"same")
    calls = [
        AdapterToolCall("one", "Write", {"file_path": "build/skip", "content": "ignored"}),
        AdapterToolCall("two", "Write", {"file_path": "../external", "content": "outside"}),
        AdapterToolCall("three", "Write", {"file_path": "keep", "content": "new"}),
        AdapterToolCall(
            "four",
            "Bash",
            {
                "command": (
                    shell_command(
                        "touch excluded .git/internal ignored.log link/out; printf changed > alias; "
                        "printf same > keep; touch tmp; rm tmp; mkdir sub; printf ok > sub/.hidden",
                        "New-Item -Type File -Path excluded,.git/internal,ignored.log,link/out,tmp; Set-Content -NoNewline -Encoding ascii alias changed; Set-Content -NoNewline -Encoding ascii keep same; Remove-Item tmp; mkdir sub; Set-Content -Encoding ascii sub/.hidden ok",
                    )
                )
            },
        ),
    ]
    session, _, _ = _make_session(
        root, monkeypatch, [_tool_request(*calls[:3]), _tool_request(calls[3]), _final("done")]
    )
    assert _collect(session)[-1].files == (FileChange("sub/.hidden", "created"),)
    assert (tmp_path / "external").read_bytes() == b"changed"


def test_budget_does_not_invent_creations_or_lose_direct_writes(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_workspace_changes, "MAX_ENTRIES", 1)
    (tmp_path / "existing").write_text("untouched")
    (tmp_path / "other").write_text("untouched")
    write = AdapterToolCall("w", "Write", {"file_path": "new", "content": "abc"})
    shell = AdapterToolCall("s", "Bash", {"command": "true"})
    session, _, _ = _make_session(tmp_path, monkeypatch, [
        _tool_request(shell, write), _final("done"),
    ])
    assert _collect(session)[-1].files == (FileChange("new", "created"),)


def _request_after(
    action: Callable[[], None], events: list[Any]
) -> Callable[[], AsyncIterator[Any]]:
    """A scripted request that runs ``action`` first, when the request is made.

    ``action`` stands for another process writing to the workspace while the
    model is busy with the previous tool results.
    """

    async def stream() -> AsyncIterator[Any]:
        action()
        for event in events:
            yield event

    return stream


def _foreign_write(root: Path, name: str) -> Callable[[], None]:
    """Another process creates ``name`` under ``root``."""
    def write() -> None:
        (root / name).write_text("other process", encoding="utf-8")

    return write


def test_foreign_writes_outside_bash_windows_are_not_reported(tmp_path, monkeypatch):
    """Only what runs inside a Bash call is observed. A file another process
    creates before the first call, between two calls and after the last one
    stays out of ``files`` however long the model takes between them."""
    first = AdapterToolCall("c1", "Bash", {"command": "true"})
    second = AdapterToolCall("c2", "Bash", {"command": "true"})
    session, _, _ = _make_session(tmp_path, monkeypatch, [
        _request_after(_foreign_write(tmp_path, "before.txt"), _tool_request(first)),
        _request_after(_foreign_write(tmp_path, "between.txt"), _tool_request(second)),
        _request_after(_foreign_write(tmp_path, "after.txt"), _final("done")),
    ])
    assert _collect(session)[-1].files == ()
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "after.txt", "before.txt", "between.txt",
    ]


def test_bash_window_reports_its_own_writes_in_call_order(tmp_path, monkeypatch):
    (tmp_path / "b.txt").write_text("original", encoding="utf-8")
    first = AdapterToolCall(
        "c1",
        "Bash",
        {
            "command": shell_command(
                "printf one > a.txt; printf two > b.txt",
                "Set-Content -Encoding ascii a.txt one; Set-Content -Encoding ascii b.txt two",
            )
        },
    )
    second = AdapterToolCall(
        "c2",
        "Bash",
        {
            "command": shell_command(
                "printf three > c.txt",
                "Set-Content -Encoding ascii c.txt three",
            )
        },
    )
    session, _, _ = _make_session(tmp_path, monkeypatch, [
        _tool_request(first),
        _request_after(_foreign_write(tmp_path, "foreign.txt"), _tool_request(second)),
        _final("done"),
    ])
    assert _collect(session)[-1].files == (
        FileChange("a.txt", "created"), FileChange("b.txt", "modified"),
        FileChange("c.txt", "created"),
    )
    assert (tmp_path / "foreign.txt").read_text(encoding="utf-8") == "other process"


def test_foreign_write_after_cancelled_bash_is_not_reported(tmp_path, monkeypatch):
    """The window of a Bash call interrupted by a cancelled turn closes with
    that turn: a file another process writes afterwards belongs to no window
    of the next turn."""
    again = AdapterToolCall("call_2", "Bash", {"command": "true"})
    session, _, _ = _make_session(tmp_path, monkeypatch, [
        _tool_request(_bash_with_pid_files(tmp_path)), _tool_request(again), _final("done"),
    ])

    async def cancel_while_running() -> list:
        events: list = []
        aiter = session.run_turn("task", "key-1").__aiter__()
        first = await aiter.__anext__()
        while isinstance(first, UsageUpdated):  # display-only usage frames
            first = await aiter.__anext__()
        events.append(first)  # ToolCallStarted
        rest = asyncio.create_task(_collect_rest(aiter, events))
        while not (
            (tmp_path / "self.pid").exists() and (tmp_path / "child.pid").exists()
        ):
            await asyncio.sleep(0.02)
        session.cancel()
        await asyncio.wait_for(rest, timeout=10)
        return events

    events = asyncio.run(cancel_while_running())
    assert isinstance(events[-1], TurnCancelled)
    self_pid, child_pid = _wait_pid_files(tmp_path)
    _wait_pid_gone(self_pid)
    _wait_pid_gone(child_pid)
    # No turn is running: another process writes before the next one starts.
    _foreign_write(tmp_path, "foreign.txt")()
    assert _collect(session)[-1].files == ()
    assert (tmp_path / "foreign.txt").read_text(encoding="utf-8") == "other process"


def test_foreign_write_after_a_held_bash_call_is_not_reported(tmp_path, monkeypatch):
    """A Bash call held back because an earlier call of its batch lacked project
    instructions never runs, yet the window it opened is closed with it: a file
    another process writes after it is not this turn's."""
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "AGENTS.md").write_text("ROOT-RULE", encoding="utf-8")
    (repo / "web").mkdir()
    (repo / "web" / "AGENTS.md").write_text("WEB-RULE", encoding="utf-8")
    # The request carries the root chain only, so a write below ``web`` is
    # refused and every later effectful call of the batch is held.
    refused = AdapterToolCall("c1", "Write", {"file_path": "web/new/a.txt", "content": "a"})
    held = AdapterToolCall("c2", "Bash", {"command": "echo ran > ran.txt"})
    fake = FakeAdapter([
        _tool_request(refused, held),
        _request_after(_foreign_write(repo, "foreign.txt"), _final("stopped")),
    ])
    monkeypatch.setattr(agent_loop, "build_adapter", lambda _entry, *_args: fake)
    config_dir = tmp_path / "state"
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(config_dir))
    session = AgentSession(OPENAI_ENTRY, AgentTools(repo, config_dir=config_dir))
    events = _collect(session)
    finished = [event for event in events if isinstance(event, ToolCallFinished)]
    assert [event.result["error"]["code"] for event in finished] == [
        "project_instructions_changed", "project_instructions_changed",
    ]
    assert not (repo / "ran.txt").exists() and not (repo / "web" / "new").exists()
    assert events[-1].files == ()
    assert (repo / "foreign.txt").read_text(encoding="utf-8") == "other process"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, timeout=30
    )


def _committed_repo(path: Path) -> Path:
    """A repository on ``main`` with one committed file and a usable identity."""
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    for key, value in (
        ("user.name", "Test"), ("user.email", "test@example.com"), ("commit.gpgsign", "false"),
    ):
        _git(path, "config", key, value)
    (path / "tracked.txt").write_text("one", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "base")
    return path


def test_git_syncs_and_commits_leave_the_turn_list(tmp_path, monkeypatch):
    """Files that differ from the turn's start only because HEAD moved are clean
    afterwards and are not listed; what the turn leaves uncommitted still is."""
    repo = _committed_repo(tmp_path / "repo")
    _git(repo, "checkout", "-q", "-b", "feature")
    (repo / "tracked.txt").write_text("two", encoding="utf-8")
    (repo / "added.txt").write_text("new", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "feature")
    (repo / "notes.txt").write_text("mine", encoding="utf-8")  # The user's own pending file
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", str(origin))
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-q", "origin", "feature")
    _git(repo, "checkout", "-q", "main")

    def edit(text: str) -> str:
        write = f"import pathlib; pathlib.Path('tracked.txt').write_text('{text}')"
        return f"{sys.executable} -c \"{write}\""

    tracked = FileChange("tracked.txt", "modified")
    turns = [
        (["git checkout -q feature"], ()),
        (["git checkout -q main"], ()),
        (["git pull -q origin feature"], ()),
        ([edit("three")], (tracked,)),
        ([edit("four"), "git commit -q -am done"], ()),
        (["git stash -q -u", "git stash pop -q"], ()),
    ]
    session, _, _ = _make_session(repo, monkeypatch, [
        event
        for commands, _ in turns
        for event in (
            *(_tool_request(AdapterToolCall(command, "Bash", {"command": command})) for command in commands),
            _final("done"),
        )
    ])
    for _, files in turns:
        assert _collect(session)[-1].files == files
    status = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True,
        check=True, timeout=30,
    ).stdout
    assert status == "?? notes.txt\n"
    assert (repo / "tracked.txt").read_text(encoding="utf-8") == "four"


def _late_foreign_writer(root: Path, name: str, delay: float) -> subprocess.Popen:
    """Another process that creates ``name`` under ``root`` after ``delay`` seconds."""
    return subprocess.Popen([
        sys.executable, "-c",
        "import sys, time; from pathlib import Path; time.sleep(float(sys.argv[2]));"
        "Path(sys.argv[1], sys.argv[3]).write_text('other process', encoding='utf-8')",
        str(root), str(delay), name,
    ])


def test_readonly_bash_leaves_foreign_writes_unattributed(tmp_path, monkeypatch):
    """A command that can only read opens no observation: a file another process
    writes while it runs is not the turn's. An opaque command's own write still is."""
    writer = _late_foreign_writer(tmp_path, "foreign.txt", 0.3)
    readonly = AdapterToolCall("look", "Bash", {"command": "sleep 1"})
    opaque = AdapterToolCall("write", "Bash", {"command": "sh -c 'echo own > own.txt'"})
    try:
        session, _, _ = _make_session(tmp_path, monkeypatch, [
            _tool_request(readonly), _final("looked"),
            _tool_request(opaque), _final("wrote"),
        ])
        assert _collect(session)[-1].files == ()
        assert (tmp_path / "foreign.txt").read_text(encoding="utf-8") == "other process"
        assert _collect(session)[-1].files == (FileChange("own.txt", "created"),)
    finally:
        writer.wait(timeout=10)


def test_nested_repository_changes_follow_its_own_status(tmp_path, monkeypatch):
    """A repository inside the workspace is asked on its own: its edit stays
    listed until committed there, which the outer repository knows nothing about."""
    repo = _committed_repo(tmp_path / "repo")
    _committed_repo(repo / "vendor" / "lib")
    target = "vendor/lib/tracked.txt"
    first = AdapterToolCall(
        "first",
        "Bash",
        {
            "command": shell_command(
                f"printf changed > {target}", f"Set-Content -Encoding ascii {target} changed"
            )
        },
    )
    second = AdapterToolCall(
        "second",
        "Bash",
        {
            "command": shell_command(
                f"printf final > {target}", f"Set-Content -Encoding ascii {target} final"
            )
        },
    )
    commit = AdapterToolCall("commit", "Bash", {"command": "git -C vendor/lib commit -qam nested"})
    session, _, _ = _make_session(repo, monkeypatch, [
        _tool_request(first), _final("edited"), _tool_request(second, commit), _final("committed"),
    ])
    assert _collect(session)[-1].files == (FileChange(target, "modified"),)
    assert _collect(session)[-1].files == ()


@pytest.mark.parametrize("git", [True, False])
@pytest.mark.parametrize("write_here", [True, False])
def test_overlap_only_the_writing_window_owns_each_path(tmp_path, monkeypatch, git, write_here):
    """A Python query is opaque to the shell classifier. It waits for a second
    Snow session to write, then actually reads the changed file in the first.
    """
    root = tmp_path / "repo"
    if git:
        _committed_repo(root)
    else:
        root.mkdir()
    # A one-entry directory scan could never reach this existing target.
    monkeypatch.setattr(agent_workspace_changes, "MAX_ENTRIES", 1)
    deep = root / "a/b/c/d/e/f"
    deep.mkdir(parents=True)
    (deep / "mine.txt").write_text("original")
    (root / "unrelated").write_text("pre-existing")
    if git:
        _git(root, "add", "a")
        _git(root, "commit", "-qm", "deep")
    script = """
import time
from pathlib import Path
Path('../ready').touch()
deadline = time.monotonic() + 8
while not Path('other.txt').exists() and time.monotonic() < deadline:
    time.sleep(.01)
print(Path('other.txt').read_text())
"""
    if write_here:
        script += "p = Path('a/b/c/d/e/f/mine.txt')\np.write_text(p.read_text() + ' updated')\n"
    (tmp_path / "request.py").write_text(script)
    command = shell_command(
        f"'{sys.executable}' - < ../request.py", f"& '{sys.executable}' ../request.py"
    )
    reader, _, reader_tools = _make_session(root, monkeypatch, [
        _tool_request(AdapterToolCall("look", "Bash", {"command": command})), _final("ok"),
    ])
    writer, _, writer_tools = _make_session(root, monkeypatch, [
        _tool_request(AdapterToolCall("own", "Write", {
            "file_path": "other.txt", "content": "from second window",
        })), _final("done"),
    ])

    async def run():
        first = []
        active = asyncio.create_task(_collect_rest(reader.run_turn("inspect", "key"), first))
        try:
            async def wait_ready():
                while not (tmp_path / "ready").exists():
                    await asyncio.sleep(.01)
            await asyncio.wait_for(wait_ready(), timeout=5)
            assert not active.done()
            second = []
            await _collect_rest(writer.run_turn("write", "key"), second)
            await asyncio.wait_for(active, timeout=10)
            assert second[-1].files == (FileChange("other.txt", "created"),)
            assert "from second window" in next(
                event.result["data"]["stdout"] for event in first
                if isinstance(event, ToolCallFinished)
            )
            assert first[-1].files == (
                (FileChange("a/b/c/d/e/f/mine.txt", "modified"),) if write_here else ()
            )
        finally:
            reader.cancel()
            await asyncio.gather(active, return_exceptions=True)
            reader_tools.close()
            writer_tools.close()

    asyncio.run(run())


def test_deep_bash_output_is_independent_of_directory_size(tmp_path, monkeypatch):
    root = _committed_repo(tmp_path / "repo")
    monkeypatch.setattr(agent_workspace_changes, "MAX_ENTRIES", 1)
    target = root / "a/b/c/d/e/f/g.txt"
    target.parent.mkdir(parents=True)
    target.write_text("v1")
    _git(root, "add", "a")
    _git(root, "commit", "-qm", "deep")
    (root / "tracked.txt").write_text("not ours")
    run = AdapterToolCall("change", "Bash", {
        "workdir": "a/b/c",
        "command": shell_command("printf v2 > d/e/f/g.txt", "Set-Content d/e/f/g.txt v2"),
    })
    session, _, _ = _make_session(root, monkeypatch, [_tool_request(run), _final("done")])
    event = _collect(session)[-1]
    assert event.files == (FileChange("a/b/c/d/e/f/g.txt", "modified"),)
    if sys.platform != "win32":
        assert not event.files_incomplete


@pytest.mark.skipif(sys.platform == "win32", reason="Bash syntax")
def test_python_heredoc_only_executed_writes_are_attributed(tmp_path, monkeypatch):
    root = _committed_repo(tmp_path / "repo")
    (root / "foreign").write_text("preexisting dirty file")
    (root / "tracked.txt").write_text("already dirty")
    cmd = f"""false && echo wrong > foreign
cp nonexistent foreign 2>/dev/null
'{sys.executable}' - <<'PYTHON'
from pathlib import Path
for name in ('tracked.txt', 'created.txt'):
    Path(name).write_text('from python')
if False:
    Path('foreign').write_text('wrong')
print(Path('foreign').read_text())
PYTHON"""
    session, _, _ = _make_session(root, monkeypatch, [
        _tool_request(AdapterToolCall("run", "Bash", {"command": cmd})), _final("done"),
    ])
    assert _collect(session)[-1].files == (
        FileChange("tracked.txt", "modified"), FileChange("created.txt", "created"),
    )
    assert (root / "foreign").read_text() == "preexisting dirty file"


@pytest.mark.skipif(sys.platform == "win32", reason="Bash heredocs")
def test_shell_write_budget_and_heredoc_body_are_separate_from_direct_writes(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_workspace_changes, "MAX_ENTRIES", 1)
    (tmp_path / "foreign").write_text("from another window")
    command = """cat > 'first file' <<'END'
echo fake > foreign
END
cat <<'END' > second
more
END"""
    session, _, _ = _make_session(tmp_path, monkeypatch, [
        _tool_request(
            AdapterToolCall("one", "Bash", {"command": command}),
            AdapterToolCall("two", "Write", {"file_path": "direct", "content": "ok"}),
        ), _final("done"),
    ], limits=LoopLimits(max_tool_result_bytes=48))
    finished = _collect(session)[-1]
    assert set(finished.files) == {
        FileChange("first file", "created"), FileChange("direct", "created"),
    }
    assert finished.files_incomplete
    assert (tmp_path / "second").read_text() == "more\n"
    assert (tmp_path / "foreign").read_text() == "from another window"
