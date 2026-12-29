"""OpenAI Responses adapter tests.

Covers the routing rule (bundled ``wire_api: responses`` endpoints go to
``/responses``, everything else stays on Chat Completions), the request
body and history encoding, stream parsing (text, reasoning summaries,
function calls, usage), failure mapping and a full ``AgentSession`` tool
round trip, all through the scripted ``httpx2.MockTransport`` seam.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx2
import pytest

from snow_agent.core import model_openai_responses
from snow_agent.core.agent_evidence import EvidencePolicy
from snow_agent.core.agent_loop import AgentSession, TurnFinished
from snow_agent.core.agent_models import ModelEntry, ThinkingChoice
from snow_agent.core.agent_recovery import PendingRequest, Recovery, decode_pending, encode_pending
from snow_agent.core.agent_session_codec import message_to_public_dict
from snow_agent.core.agent_tools import WorkspaceTools
from snow_agent.core.errors import SnowError
from snow_agent.core.model_adapter import (
    OpenAIModelAdapter,
    OpenAIResponsesModelAdapter,
    build_adapter,
)
from snow_agent.core.model_messages import (
    AssistantDone,
    NeutralMessage,
    StreamDone,
    TextDelta,
    TextPart,
    ThinkingDelta,
    ThinkingEnded,
    ThinkingPart,
    ToolCall,
    ToolCallInvalid,
    ToolCallPart,
    ToolResultPart,
)
from snow_agent.core.model_openai_responses import uses_responses_api

OPENAI_ENTRY = ModelEntry(
    id="OpenAI/gpt-6.2-astra",
    provider="OpenAI",
    protocol="openai",
    base_url="https://api.openai.com/v1",
    model="gpt-6.2-astra",
    api_key_path=Path("/cfg/k.env"),
    reasoning_options=({"type": "effort", "values": ["low", "medium", "high", "xhigh", "max"]},),
)

CHAT_ENTRY = replace(OPENAI_ENTRY, base_url="https://api.example.com/v1")

_TOOLS = [
    {"name": "Glob", "description": "Find files.", "parameters": {"type": "object"}},
]

_USAGE = {
    "input_tokens": 1200,
    "output_tokens": 350,
    "total_tokens": 1550,
    "input_tokens_details": {"cached_tokens": 800},
    "output_tokens_details": {"reasoning_tokens": 120},
}


class FakeHttp:
    """Scripted ``httpx2`` transport installed over the SDK client seam."""

    def __init__(self) -> None:
        self.requests: list[Any] = []
        self.responses: list[Any] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> FakeHttp:
        from openai import AsyncOpenAI

        transport = httpx2.MockTransport(self)

        def factory(base_url: str, api_key: str) -> Any:
            http = httpx2.AsyncClient(transport=transport)
            return AsyncOpenAI(
                base_url=base_url, api_key=api_key, http_client=http, max_retries=0
            )

        monkeypatch.setattr(model_openai_responses, "_openai_sdk_client", factory)
        return self

    def __call__(self, request: Any) -> Any:
        self.requests.append(request)
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, tuple):
            status, body = item
            return httpx2.Response(
                status,
                headers={"content-type": "application/json"},
                content=body,
                request=request,
            )
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_async_chunks(item),
            request=request,
        )


async def _run_all(iterator: Any) -> list:
    events = []
    async for event in iterator:
        events.append(event)
    return events


def _async_chunks(chunks: list[bytes]) -> AsyncIterator[bytes]:
    async def gen() -> AsyncIterator[bytes]:
        for chunk in chunks:
            yield chunk

    return gen()


def _sse(events: list[dict[str, Any]]) -> list[bytes]:
    """Responses SSE frames; the endpoint ends after ``response.completed``."""
    return [f"data: {json.dumps(event)}\n\n".encode() for event in events]


def _text(delta: str) -> dict[str, Any]:
    return {"type": "response.output_text.delta", "delta": delta}


def _summary(delta: str) -> dict[str, Any]:
    return {"type": "response.reasoning_summary_text.delta", "delta": delta}


def _call(call_id: str, name: str, arguments: str) -> dict[str, Any]:
    return {
        "type": "response.output_item.done",
        "item": {
            "type": "function_call",
            "call_id": call_id,
            "name": name,
            "arguments": arguments,
        },
    }


def _completed(usage: Any = _USAGE) -> dict[str, Any]:
    return {"type": "response.completed", "response": {"status": "completed", "usage": usage}}


def _stream(adapter: Any, history: Any = None, tools: Any = None, **kwargs: Any) -> list:
    return asyncio.run(
        _run_all(
            adapter.stream(
                history if history is not None else [adapter.user_message("hi")],
                _TOOLS if tools is None else tools,
                "key-1",
                **kwargs,
            )
        )
    )


def _body(fake: FakeHttp, index: int = 0) -> dict[str, Any]:
    return json.loads(fake.requests[index].content)


def _max_effort() -> ThinkingChoice:
    return ThinkingChoice(label="thinking: max", kind="effort", effort="max")


# ---- routing ------------------------------------------------------------------------


def test_bundled_responses_endpoint_routes_to_responses_adapter() -> None:
    assert isinstance(build_adapter(OPENAI_ENTRY), OpenAIResponsesModelAdapter)
    trailing = replace(OPENAI_ENTRY, base_url="https://api.openai.com/v1/")
    assert isinstance(build_adapter(trailing), OpenAIResponsesModelAdapter)


def test_other_openai_endpoints_stay_on_chat_completions() -> None:
    assert isinstance(build_adapter(CHAT_ENTRY), OpenAIModelAdapter)
    assert not uses_responses_api(CHAT_ENTRY)
    assert not uses_responses_api(replace(OPENAI_ENTRY, protocol="anthropic"))


# ---- request body and history encoding -----------------------------------------------


def test_request_targets_responses_with_store_false_and_flat_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeHttp().install(monkeypatch)
    fake.responses.append(_sse([_text("pong"), _completed()]))
    _stream(build_adapter(replace(OPENAI_ENTRY, max_tokens=65536)), thinking=_max_effort())
    request = fake.requests[0]
    assert str(request.url) == "https://api.openai.com/v1/responses"
    assert request.headers["authorization"] == "Bearer key-1"
    body = _body(fake)
    assert body["model"] == "gpt-6.2-astra"
    assert body["stream"] is True
    assert body["store"] is False
    assert "max_tokens" not in body and "max_output_tokens" not in body
    assert body["reasoning"] == {"effort": "max"}
    assert body["tools"] == [
        {
            "type": "function",
            "name": "Glob",
            "description": "Find files.",
            "parameters": {"type": "object"},
        }
    ]
    assert body["input"] == [{"role": "user", "content": "hi"}]
    assert "stream_options" not in body
    assert "reasoning_effort" not in body


def test_responses_sends_subagent_role_separately_from_task(monkeypatch):
    fake = FakeHttp().install(monkeypatch)
    fake.responses.append(_sse([_text("pong"), _completed()]))
    adapter = build_adapter(OPENAI_ENTRY)
    _stream(adapter, history=[
        NeutralMessage("system", (TextPart("Role instruction"),)),
        adapter.user_message("Assigned task"),
    ])
    assert _body(fake)["input"] == [
        {"role": "system", "content": "Role instruction"},
        {"role": "user", "content": "Assigned task"},
    ]


def test_without_a_chosen_intensity_no_reasoning_parameter_is_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The Chat Completions compat rule (reasoning_effort="none" for
    # gpt-6-luna with tools) must not leak into the Responses request.
    fake = FakeHttp().install(monkeypatch)
    fake.responses.append(_sse([_text("ok"), _completed(None)]))
    entry = replace(OPENAI_ENTRY, id="OpenAI/gpt-6-luna", model="gpt-6-luna")
    events = _stream(build_adapter(entry))
    assert "reasoning" not in _body(fake)
    assert isinstance(events[-1], StreamDone)
    assert events[-1].usage is None


def test_history_encodes_tool_calls_and_omits_reasoning(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeHttp().install(monkeypatch)
    fake.responses.append(_sse([_text("done"), _completed()]))
    history = [
        NeutralMessage(role="user", parts=(TextPart(text="list notes"),)),
        NeutralMessage(
            role="assistant",
            parts=(
                ThinkingPart(thinking="hidden trace", signature=None),
                TextPart(text="Let me look."),
                ToolCallPart(
                    call_id="call_a",
                    name="Glob",
                    arguments={"pattern": "n"},
                    raw_args='{"pattern":"n"}',
                ),
                ToolCallPart(call_id="call_b", name="Read", arguments=None, raw_args="not json"),
            ),
        ),
        NeutralMessage(
            role="tool",
            parts=(ToolResultPart(call_id="call_a", name="Glob", content='["a.md"]'),),
        ),
        NeutralMessage(
            role="tool",
            parts=(ToolResultPart(call_id="call_b", name="Read", content="{}"),),
        ),
    ]
    _stream(build_adapter(OPENAI_ENTRY), history=history)
    assert _body(fake)["input"] == [
        {"role": "user", "content": "list notes"},
        {"role": "assistant", "content": "Let me look."},
        {
            "type": "function_call",
            "call_id": "call_a",
            "name": "Glob",
            "arguments": '{"pattern":"n"}',
        },
        {"type": "function_call", "call_id": "call_b", "name": "Read", "arguments": "not json"},
        {"type": "function_call_output", "call_id": "call_a", "output": '["a.md"]'},
        {"type": "function_call_output", "call_id": "call_b", "output": "{}"},
    ]


def test_assistant_message_without_text_encodes_only_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeHttp().install(monkeypatch)
    fake.responses.append(_sse([_text("done"), _completed()]))
    history = [
        NeutralMessage(
            role="assistant",
            parts=(ToolCallPart(call_id="call_a", name="Glob", arguments={}, raw_args="{}"),),
        ),
    ]
    _stream(build_adapter(OPENAI_ENTRY), history=history)
    assert _body(fake)["input"] == [
        {"type": "function_call", "call_id": "call_a", "name": "Glob", "arguments": "{}"}
    ]


def test_custom_headers_and_thinking_param_overrides_are_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeHttp().install(monkeypatch)
    fake.responses.append(_sse([_text("ok"), _completed()]))
    entry = replace(
        OPENAI_ENTRY,
        headers={"X-Trace": "t-{api_key}"},
        thinking_params={"effort": "reasoning.effort"},
    )
    _stream(build_adapter(entry), thinking=_max_effort())
    request = fake.requests[0]
    assert request.headers["x-trace"] == "t-key-1"
    # A dotted ``thinking_params`` override already names the Responses
    # field and travels as-is instead of the ``reasoning_effort`` default.
    assert _body(fake)["reasoning"] == {"effort": "max"}


def test_without_tools_no_tools_parameter_is_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeHttp().install(monkeypatch)
    fake.responses.append(_sse([_text("ok"), _completed()]))
    _stream(build_adapter(OPENAI_ENTRY), tools=[])
    assert "tools" not in _body(fake)


# ---- stream parsing -------------------------------------------------------------------


def test_stream_parses_text_summary_calls_and_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeHttp().install(monkeypatch)
    fake.responses.append(
        _sse(
            [
                _summary("think"),
                _summary("ing"),
                {"type": "response.reasoning_summary_text.done", "text": "thinking"},
                _text("Hey"),
                _text("!"),
                _call("call_a", "Glob", '{"pattern":"n"}'),
                _call("call_b", "Read", "broken"),
                _completed(),
            ]
        )
    )
    events = _stream(build_adapter(OPENAI_ENTRY))
    assert [event.text for event in events if isinstance(event, ThinkingDelta)] == [
        "think",
        "ing",
    ]
    assert events[2] == ThinkingEnded()
    assert "".join(event.text for event in events if isinstance(event, TextDelta)) == "Hey!"
    calls = [event for event in events if isinstance(event, (ToolCall, ToolCallInvalid))]
    assert calls[0] == ToolCall(call_id="call_a", name="Glob", arguments={"pattern": "n"})
    assert isinstance(calls[1], ToolCallInvalid)
    assert calls[1].call_id == "call_b"
    assert calls[1].raw_args == "broken"
    done = events[-1]
    assert isinstance(done, StreamDone)
    assert done.usage is not None
    assert done.usage.input_tokens == 1200  # Responses input_tokens includes cached
    assert done.usage.output_tokens == 350  # output_tokens includes reasoning
    assert done.usage.total_tokens == 1550
    assert done.usage.cached_input_tokens == 800
    assert done.usage.reasoning_tokens == 120
    assert done.usage.provider_reported is True
    message = next(event.message for event in events if isinstance(event, AssistantDone))
    assert message["content"] == "Hey!"
    assert message["tool_calls"] == [
        {
            "id": "call_a",
            "type": "function",
            "function": {"name": "Glob", "arguments": '{"pattern":"n"}'},
        },
        {"id": "call_b", "type": "function", "function": {"name": "Read", "arguments": "broken"}},
    ]
    assert message.parts[0] == ThinkingPart(thinking="thinking", signature=None)


@pytest.mark.parametrize("source", ["done", "completed", "both"])
def test_stateless_reasoning_order_and_pending_restore(monkeypatch, source):
    fake = FakeHttp().install(monkeypatch)
    first = {"type": "reasoning", "id": "rs_a", "encrypted_content": "private-a", "summary": []}
    second = dict(first, id="rs_b", encrypted_content="private-b", status="completed")
    call_a = _call("a", "Glob", "{}")["item"]
    call_b = _call("b", "Read", "{}")["item"]
    message = {
        "type": "message", "role": "assistant", "phase": "commentary",
        "content": [{"type": "output_text", "text": "Checking"}],
    }
    output = [first, message, call_a, second, call_b]
    frames = [
        {"type": "response.output_item.added", "output_index": 0,
         "item": dict(first, encrypted_content="partial")},
        _summary("display"), dict(_text("Checking"), output_index=1),
    ]
    if source != "completed":
        frames.extend(
            {"type": "response.output_item.done", "output_index": i, "item": output[i]}
            for i in (0, 1, 2, 4, 3)
        )
    end = _completed()
    if source != "done":
        end["response"]["output"] = output
    fake.responses.extend([_sse([*frames, end]), _sse([_text("done"), _completed()])])
    adapter = build_adapter(OPENAI_ENTRY)
    events = _stream(adapter)
    assistant = next(event.message for event in events if isinstance(event, AssistantDone))
    assert [e.text for e in events if isinstance(e, ThinkingDelta)] == ["display"]
    calls = [e for e in events if isinstance(e, ToolCall)]
    assert [call.call_id for call in calls] == ["a", "b"]
    results = adapter.tool_results_message(calls, [{"ok": True}, {"ok": True}])
    history = (adapter.user_message("hi"), assistant, *results)
    pending = PendingRequest(Recovery("minute"), history, (), "hi", "auto")
    restored = decode_pending(encode_pending(pending)).messages
    assert restored == history
    _stream(build_adapter(OPENAI_ENTRY), history=restored)
    assert _body(fake)["include"] == ["reasoning.encrypted_content"]
    wire = _body(fake, 1)["input"]
    assert wire[1:6] == [
        first, {"role": "assistant", "content": "Checking", "phase": "commentary"},
        call_a, second, call_b,
    ]
    assert [m["call_id"] for m in wire[6:]] == ["a", "b"]
    assert "display" not in json.dumps(wire)
    assert "private" not in str(EvidencePolicy().project(restored, 1))
    public = message_to_public_dict(assistant)
    assert [p["type"] for p in public["parts"]] == ["thinking", "text", "tool_call", "tool_call"]
    assert public["parts"][0]["thinking"] == "display"
    assert public["parts"][1] == {"type": "text", "text": "Checking"}
    assert "private" not in json.dumps(public)
    assert "reasoning_source" not in public
    for other in (replace(OPENAI_ENTRY, model="other"), CHAT_ENTRY):
        switched = build_adapter(other).encode_history(restored)
        assert "private" not in json.dumps(switched)
        assert "display" not in json.dumps(switched)
        assert "Checking" in json.dumps(switched)


def test_summary_and_unusable_reasoning_are_not_replayed(monkeypatch):
    fake = FakeHttp().install(monkeypatch)
    item = {"type": "reasoning", "id": "rs_a", "summary": [{"type": "summary_text", "text": "s"}]}
    fake.responses.append(_sse([
        _summary("display"),
        {"type": "response.output_item.done", "item": item},
        {"type": "response.output_item.done",
         "item": dict(item, encrypted_content="partial", status="incomplete")},
        _text("answer"), _completed(),
    ]))
    adapter = build_adapter(OPENAI_ENTRY)
    assistant = next(e.message for e in _stream(adapter) if isinstance(e, AssistantDone))
    assert adapter.encode_history([assistant]) == [{"role": "assistant", "content": "answer"}]


def test_stream_without_completed_event_is_interrupted(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeHttp().install(monkeypatch)
    fake.responses.append(_sse([_text("partial"), {"type": "response.failed"}]))
    with pytest.raises(SnowError) as exc:
        _stream(build_adapter(OPENAI_ENTRY))
    assert exc.value.code == "model_stream_interrupted"


def test_http_400_maps_to_model_request_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeHttp().install(monkeypatch)
    fake.responses.append(
        (400, json.dumps({"error": {"message": "upstream exploded key-1"}}).encode())
    )
    with pytest.raises(SnowError) as exc:
        _stream(build_adapter(OPENAI_ENTRY))
    assert exc.value.code == "model_request_failed"
    assert exc.value.details == {
        "model_id": "OpenAI/gpt-6.2-astra",
        "provider": "OpenAI",
        "status_code": 400,
    }
    assert "upstream exploded" not in exc.value.message
    assert "key-1" not in exc.value.message
    assert len(fake.requests) == 1


def test_call_missing_ids_get_index_derived_ones(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeHttp().install(monkeypatch)
    fake.responses.append(
        _sse(
            [
                {
                    "type": "response.output_item.done",
                    "item": {"type": "function_call", "arguments": "{}"},
                },
                _completed(None),
            ]
        )
    )
    events = _stream(build_adapter(OPENAI_ENTRY))
    call = next(event for event in events if isinstance(event, ToolCall))
    assert call == ToolCall(call_id="call_0", name="", arguments={})


def test_tool_names_arrive_declared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A name in another spelling reaches the turn events as the declared one."""
    fake = FakeHttp().install(monkeypatch)
    fake.responses.append(
        _sse(
            [
                _call("call_w", "write", '{"file_path":"out.txt","content":"data"}'),
                _completed(_USAGE),
            ]
        )
    )
    events = _stream(build_adapter(OPENAI_ENTRY), tools=WorkspaceTools(tmp_path).schemas())
    calls = [event for event in events if isinstance(event, ToolCall)]
    assert [(call.call_id, call.name) for call in calls] == [("call_w", "Write")]


# ---- agent session round trip -----------------------------------------------------------


def test_incomplete_status_on_completed_frame_continues_to_snapshot_only_text(
    tmp_path, monkeypatch,
):
    fake = FakeHttp().install(monkeypatch)
    truncated = _completed()
    truncated["response"].update(
        status="incomplete", incomplete_details={"reason": "max_output_tokens"}
    )
    answer = _completed(None)
    answer["response"]["output"] = [
        {"type": "message", "content": [{"type": "output_text", "text": "answer"}]}
    ]
    fake.responses = [_sse([_summary("private"), truncated]), _sse([answer])]
    session = AgentSession(OPENAI_ENTRY, WorkspaceTools(tmp_path))
    events = asyncio.run(_run_all(session.run_turn("task", "key-1")))
    assert isinstance(events[-1], TurnFinished) and events[-1].reply == "answer"
    assert events[-1].usage.session_usage.output_tokens == 350
    assert len(fake.requests) == 2
    assert "private" not in repr(_body(fake, 1)["input"])
    assert session.conversation_history[-1].parts == (TextPart("answer"),)


@pytest.mark.parametrize("source", ["started", "snapshot", "done", "conflict"])
def test_incomplete_responses_call_never_executes_even_with_parseable_arguments(
    tmp_path, monkeypatch, source,
):
    fake = FakeHttp().install(monkeypatch)
    call = _call("unsafe", "Write", '{"file_path":"unexpected","content":"text"}')
    call["item"]["status"] = "incomplete"
    end = {"type": "response.incomplete", "response": {
        "status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"},
    }}
    if source == "started":
        call["type"] = "response.output_item.added"
        call["item"]["status"] = "in_progress"
    if source == "snapshot":
        end["response"]["output"] = [call["item"]]
    if source == "conflict":
        call["item"]["status"] = "completed"
        end["response"]["output"] = [dict(call["item"], status="in_progress")]
    frames = [end] if source == "snapshot" else [call, end]
    fake.responses = [_sse(frames), _sse([_text("ok"), _completed()])]
    session = AgentSession(OPENAI_ENTRY, WorkspaceTools(tmp_path))
    events = asyncio.run(_run_all(session.run_turn("task", "key-1")))
    assert isinstance(events[-1], TurnFinished) and events[-1].reply == "ok"
    assert not (tmp_path / "unexpected").exists()
    question, attempted, result = _body(fake, 1)["input"]
    assert question["role"] == "user" and attempted["arguments"] == "{}"
    assert result["type"] == "function_call_output" and result["call_id"] == "unsafe"
    assert "smaller tool calls" in result["output"]


def test_agent_session_tool_round_trip_over_responses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeHttp().install(monkeypatch)
    write_args = json.dumps({"file_path": "out.txt", "content": "data"})
    fake.responses.extend(
        [
            _sse([_call("call_w", "Write", write_args), _completed(_USAGE)]),
            _sse([_text("written"), _completed(None)]),
        ]
    )
    session = AgentSession(OPENAI_ENTRY, WorkspaceTools(tmp_path))
    events = asyncio.run(_run_all(session.run_turn("write out.txt", "key-1")))

    assert isinstance(events[-1], TurnFinished)
    assert events[-1].reply == "written"
    assert (tmp_path / "out.txt").read_text(encoding="utf-8") == "data"
    # Usage of the first sub-request joined the session totals.
    assert events[-1].usage.session_usage.input_tokens == 1200
    assert str(fake.requests[0].url) == "https://api.openai.com/v1/responses"
    first = _body(fake)
    assert first["input"] == [{"role": "user", "content": "write out.txt"}]
    assert "Write" in {tool["name"] for tool in first["tools"]}
    follow_up = _body(fake, 1)["input"]
    assert follow_up[:2] == [
        {"role": "user", "content": "write out.txt"},
        {"type": "function_call", "call_id": "call_w", "name": "Write", "arguments": write_args},
    ]
    assert len(follow_up) == 3
    output = follow_up[2]
    assert output["type"] == "function_call_output"
    assert output["call_id"] == "call_w"
    assert output["output"] == "Created file out.txt"
