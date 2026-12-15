"""Request preparation, protocol equivalence and the live session boundary."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from snow_agent.core import agent_compaction, agent_loop
from snow_agent.core.agent_context import PreparedRequest, build_primer, prepare_request
from snow_agent.core.agent_events import TurnFinished, UsageUpdated
from snow_agent.core.agent_loop import AgentSession
from snow_agent.core.agent_models import ModelEntry
from snow_agent.core.agent_session_codec import new_session_id
from snow_agent.core.agent_session_store import SessionStore
from snow_agent.core.agent_sessions import SessionPersistenceController
from snow_agent.core.agent_tools import WorkspaceTools
from snow_agent.core.agent_usage import estimate_history_tokens, estimate_text_tokens
from snow_agent.core.model_adapter import (
    AnthropicModelAdapter,
    OpenAIModelAdapter,
    OpenAIResponsesModelAdapter,
)
from snow_agent.core.model_limits import LimitSignal
from snow_agent.core.model_messages import (
    AssistantDone,
    NeutralMessage,
    OpaqueReasoningPart,
    RedactedThinkingPart,
    StreamDone,
    TextDelta,
    TextPart,
    ThinkingPart,
    TokenUsage,
    ToolCall,
    ToolCallPart,
    ToolResultPart,
    neutral_user_message,
)
from snow_agent.core.model_transport import ModelLimitError

ENTRY = ModelEntry(
    "local/test",
    "local",
    "openai",
    "https://example.invalid/v1",
    "test",
    Path("key"),
    context_window=8000,
)
USER = neutral_user_message("inspect")
ANSWER = NeutralMessage("assistant", (TextPart("done"),))
SCHEMA = {"name": "Read", "description": "Read file", "parameters": {"type": "object"}}


def _batch(*ids: str) -> NeutralMessage:
    return NeutralMessage("assistant", tuple(ToolCallPart(i, "Read", {}, "{}") for i in ids))


def _result(call_id: str, content: str = "text") -> NeutralMessage:
    return NeutralMessage("tool", (ToolResultPart(call_id, "Read", content),))


def test_window_and_reservation_edges():
    def budget(window, reserve=0, history=(USER,)):
        return prepare_request(
            history, (), primer_count=0, context_window=window, reserved_tokens=reserve
        ).budget

    unknown = budget(None, 20)
    assert unknown.input_tokens == unknown.message_tokens == estimate_history_tokens([USER])
    assert unknown.tool_tokens == 0
    assert unknown.input_budget is unknown.remaining_tokens is unknown.fits is None
    size = unknown.input_tokens
    for reserve in (0, 13):
        exact = budget(size + reserve, reserve)
        assert exact.input_budget == size and exact.remaining_tokens == 0
        assert exact.fits is True
        short = budget(size + reserve - 1, reserve)
        assert short.remaining_tokens == -1 and short.fits is False
    assert budget(5, 5, ()).fits is True
    oversized = budget(5, 6, ())
    assert oversized.input_budget == oversized.remaining_tokens == 0
    assert oversized.fits is False
    with pytest.raises(ValueError):
        budget(None, -1)


@pytest.mark.parametrize("system,primer", [(None, None), (None, "workspace"), ("sys", "ws")])
def test_complete_batches_and_protocol_encoding(system, primer):
    head = build_primer(system, primer, plan_mode=False)
    history = [
        USER,
        NeutralMessage(
            "assistant",
            (
                ThinkingPart("think", "signature"),
                RedactedThinkingPart("encrypted"),
                OpaqueReasoningPart({"type": "custom", "payload": {"array": [1]}}, "anthropic"),
                TextPart("Inspecting"),
                ToolCallPart("A", "Read", {"path": "目录"}, '{ "path": "目录" }'),
                ToolCallPart("B", "Read", None, '{"invalid":'),
            ),
        ),
        _result("A", '{"ok":true,"data":{"path":"目录"}}'),
        _result("B", '{"ok":false,"error":{"message":"bad JSON"}}'),
        _batch("C"),
        _result("C"),
        ANSWER,
    ]
    original = deepcopy([*head, *history])
    live = [*head, *history]
    schemas = [deepcopy(SCHEMA)]
    request = prepare_request(live, schemas, primer_count=len(head), context_window=1)
    live.clear()
    schemas[0]["parameters"].clear()
    assert request.messages == tuple(original)
    assert request.tools == (SCHEMA,)
    assert request.cut_points == (1, 4, 6)
    for k in request.cut_points:
        left, right = history[:k], history[k:]
        assert left and right and left + right == list(request.messages[len(head) :])
        for side in (left, right):
            parts = [part for item in side for part in item.parts]
            assert [p.call_id for p in parts if isinstance(p, ToolCallPart)] == [
                p.call_id for p in parts if isinstance(p, ToolResultPart)
            ]
    for adapter in (
        OpenAIModelAdapter(ENTRY),
        OpenAIResponsesModelAdapter(ENTRY),
        AnthropicModelAdapter(replace(ENTRY, protocol="anthropic")),
    ):
        assert adapter.encode_history(request.messages) == adapter.encode_history(original)
    assert request.messages == tuple(original)


@pytest.mark.parametrize(
    "tail",
    [
        [_batch("A")],
        [_batch("A", "B"), _result("B")],
        [_batch("A", "B"), _result("A"), _result("A")],
        [_batch("A", "A"), _result("A")],
        [_batch("A"), _result("B")],
        [_batch(""), _result("")],
        [_result("A")],
        [_batch("A"), USER, _result("A")],
        [_batch("A"), _batch("B"), _result("A"), _result("B")],
        [_batch("A"), _result("A"), _result("A")],
        [replace(_batch("A"), role="user"), _result("A")],
        [_batch("A"), replace(_result("A"), role="assistant")],
        [NeutralMessage("tool", ())],
    ],
)
def test_ambiguous_history_invalidates_even_earlier_cuts_without_editing(tail):
    history = [USER, ANSWER, *tail]
    original = deepcopy(history)
    request = prepare_request(history, (), primer_count=0, context_window=None)
    assert request.cut_points == ()
    assert request.messages == tuple(original)


def test_empty_and_repeated_batch_local_ids():
    def cuts(*items):
        return prepare_request(items, (), primer_count=0, context_window=None).cut_points

    assert cuts() == cuts(USER) == cuts(_batch("A"), _result("A")) == ()
    assert cuts(_batch("A", "B"), _result("B"), _result("A"), _batch("A"), _result("A")) == (3,)


def test_estimate_tracks_visible_text_arguments_reasoning_and_schemas():
    def measure(line="a", metadata="", tools=(), call=None):
        content = json.dumps(
            {
                "ok": True,
                "data": {"path": "file", "lines": [{"line": 1, "text": line}], "extra": metadata},
            }
        )
        return prepare_request(
            [USER, call or _batch("A"), _result("A", content)],
            tools,
            primer_count=0,
            context_window=None,
        ).budget

    base = measure()
    assert measure(metadata="hidden" * 1000) == base
    assert measure(line="a" * 401).input_tokens == base.input_tokens + 100
    schema = measure(tools=[SCHEMA])
    assert schema.message_tokens == base.message_tokens
    assert schema.input_tokens == base.input_tokens + schema.tool_tokens > base.input_tokens
    assert measure(tools=[SCHEMA, dict(SCHEMA, name="Bash")]).tool_tokens > schema.tool_tokens
    for part in (
        ToolCallPart("A", "Read" * 100, {}, "{}"),
        ToolCallPart("A", "Read", None, "invalid" * 100),
        ThinkingPart("think", "signature" * 100),
        RedactedThinkingPart("encrypted" * 100),
        OpaqueReasoningPart({"payload": ["opaque" * 100]}),
    ):
        assert measure(call=NeutralMessage("assistant", (part,))).input_tokens > base.input_tokens
    head = build_primer("system", "workspace", plan_mode=False)
    assert [message.role for message in head] == ["system", "user"]
    assert head[0]["content"] == "system" and head[1]["content"] == "workspace"
    with_head = prepare_request([*head, USER], (), primer_count=2, context_window=10)
    assert with_head.budget.message_tokens == (
        estimate_history_tokens([USER])
        + 4 + estimate_text_tokens("system")
        + 4 + estimate_text_tokens("workspace")
    )


@pytest.fixture
def prepared(monkeypatch):
    requests: list[PreparedRequest] = []

    def capture(*args, **kwargs):
        request = prepare_request(*args, **kwargs)
        requests.append(request)
        return request

    monkeypatch.setattr(agent_compaction, "prepare_request", capture)
    return requests


def _run(session, task, **kwargs):
    async def drive():
        return [e async for e in session.run_turn(task, "key", **kwargs)]

    return asyncio.run(drive())


def test_live_overflow_usage_persistence_and_restore(tmp_path, monkeypatch, prepared):
    (tmp_path / "large.txt").write_text(("abcdefghij" * 4 + "\n") * 950, encoding="utf-8")
    tools = WorkspaceTools(tmp_path)
    schemas = Mock(wraps=tools.schemas)
    monkeypatch.setattr(tools, "schemas", schemas)
    actual = []
    usage = TokenUsage(input_tokens=50, output_tokens=10, total_tokens=60, provider_reported=True)

    class Adapter:
        async def stream(self, history, tools, key, *, thinking=None):
            actual.append((history, tools))
            if len(actual) == 1:
                args = {"file_path": "large.txt"}
                yield ToolCall("A", "Read", args)
                yield AssistantDone(
                    NeutralMessage(
                        "assistant", (ToolCallPart("A", "Read", args, json.dumps(args)),)
                    )
                )
            else:
                yield TextDelta("done")
                yield AssistantDone(ANSWER)
            yield StreamDone(usage=usage)

    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_: Adapter())
    session = AgentSession(ENTRY, tools, primer="first")
    store = SessionStore(tmp_path / "config")
    sid = new_session_id()
    controller = SessionPersistenceController(
        store=store,
        session_id=sid,
        cwd=str(tmp_path),
        entry=ENTRY,
        thinking=None,
        lock=None,
        persisted=False,
        mode="run",
    )
    try:
        events = _run(session, "inspect")
        assert isinstance(events[-1], TurnFinished)
        assert len(actual) == len(prepared) == schemas.call_count == 2
        first, second = prepared
        assert first.messages == (neutral_user_message("first"), USER)
        assert first.budget.fits and first.budget.reserved_tokens == 1600
        assert second.messages == session.history[:-1] and second.cut_points == (1,)
        assert "abcdefghij" in second.messages[-1]["content"]
        assert second.budget.fits is False
        updates = [e.snapshot for e in events if isinstance(e, UsageUpdated)]
        assert [u.context_tokens for u in updates] == [60, 60]
        assert updates[0].context_ratio < 0.8 and not session.needs_compaction()
        assert session.usage_snapshot.session_usage.total_tokens == 120
        assert session.usage_snapshot.session_requests == 2
        controller.commit_finished_turn(session, user_text="inspect", reply="done")
        prior = session.conversation_history
        assert store.load_session(sid).messages == prior

        session.switch_model(replace(ENTRY, context_window=100))
        assert isinstance(_run(session, "next")[-1], TurnFinished)
        assert prepared[2].budget.context_window == 100 and not prepared[2].budget.fits
        assert prepared[3].budget.input_tokens < prepared[2].budget.input_tokens
        controller.commit_finished_turn(
            session, user_text="next", reply="done", entry=session.entry
        )
        loaded = store.load_session(sid, include_turns=True)
        delta = (neutral_user_message("next"), ANSWER)
        assert loaded.messages == session.conversation_history == prior + delta
        assert [t.messages for t in loaded.turns] == [prior, delta]
        restored = AgentSession(
            session.entry,
            tools,
            primer="fresh",
            initial_history=loaded.messages,
        )
        assert restored.usage_snapshot.session_requests == 0
        assert isinstance(_run(restored, "again")[-1], TurnFinished)
        assert prepared[4].messages == (
            neutral_user_message("fresh"),
            *loaded.messages,
            neutral_user_message("again"),
        )
        assert prepared[5].budget.context_window == 100
        assert prepared[5].budget.remaining_tokens < 0
        assert "Snow compacted Read result" in prepared[5].messages[3]["content"]
        assert prepared[5].budget.input_tokens < prepared[4].budget.input_tokens
        assert len(actual) == schemas.call_count == 4 and len(prepared) == 6
        sent = [prepared[index] for index in (0, 1, 3, 5)]
        for (messages, definitions), request in zip(actual, sent, strict=True):
            assert messages is request.messages and definitions is request.tools
        assert len(actual[0][0]) == 2
    finally:
        controller.close()


def test_automatic_retry_reprepares_without_accumulating_usage(tmp_path, monkeypatch, prepared):
    inputs = []

    class Adapter:
        async def stream(self, history, tools, key, *, thinking=None):
            inputs.append(history)
            if len(inputs) == 1:
                raise ModelLimitError(LimitSignal("minute", retry_at=0), ENTRY, 429)
            yield AssistantDone(ANSWER)
            yield StreamDone()

    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_: Adapter())
    session = AgentSession(ENTRY, WorkspaceTools(tmp_path))
    events = _run(session, "inspect")
    assert isinstance(events[-1], TurnFinished)
    assert len(inputs) == len(prepared) == 2
    assert prepared[0] == prepared[1] and prepared[0] is not prepared[1]
    assert inputs[0] is prepared[0].messages and inputs[1] is prepared[1].messages
    assert inputs == [(USER,), (USER,)]
    assert session.usage_snapshot.session_requests == 1
    assert sum(isinstance(e, UsageUpdated) for e in events) == 1
