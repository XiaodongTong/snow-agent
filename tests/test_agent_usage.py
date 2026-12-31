"""Token usage collection, context window resolution and tracker tests.

Unit level covers the protocol usage extractors and the tracker; adapter
level drives the real OpenAI / Anthropic adapters through the same scripted
``httpx2.MockTransport`` seam as ``test_agent_loop.py`` (SSE frames with a
final usage frame, a 400 rejecting ``stream_options``); loop level runs
``AgentSession`` against a scripted fake adapter for ``UsageUpdated``
streams, rollback semantics, model switching and ``needs_compaction``.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import fields
from pathlib import Path
from typing import Any

import httpx2
import pytest

from snow_agent.core import model_anthropic, model_openai
from snow_agent.core.agent_loop import (
    AgentSession,
    ToolCallFinished,
    TurnCancelled,
    TurnFailed,
    TurnFinished,
    UsageUpdated,
)
from snow_agent.core.agent_models import ModelEntry
from snow_agent.core.agent_runtime import ONESHOT_CAPABILITIES, AgentRuntime, RuntimeSpec
from snow_agent.core.agent_tools import WorkspaceTools
from snow_agent.core.agent_usage import (
    ContextUsageSnapshot,
    SessionUsageTracker,
    TokenUsage,
    add_usage,
    attach_requested_usage,
    empty_usage_dict,
    estimate_history_tokens,
    extract_anthropic_usage,
    extract_openai_responses_usage,
    extract_openai_usage,
    format_run_usage_line,
    format_status_usage,
    requested_usage,
    resolve_context_window,
    usage_to_dict,
)
from snow_agent.core.errors import SnowError
from snow_agent.core.model_adapter import build_adapter
from snow_agent.core.model_messages import (
    AssistantDone,
    NeutralMessage,
    RequestMetrics,
    StreamDone,
    TextDelta,
    TextPart,
    ToolCallPart,
    ToolResultPart,
)
from snow_agent.core.model_transport import _anthropic_base_url

# ---- shared fixtures ------------------------------------------------------------


class FakeHttp:
    """Scripted httpx2 transport (same shape as test_agent_loop's fixture)."""

    def __init__(self) -> None:
        self.requests: list[Any] = []
        self.responses: list[Any] = []

    def install_openai(self, monkeypatch: pytest.MonkeyPatch) -> FakeHttp:
        from openai import AsyncOpenAI

        transport = httpx2.MockTransport(self)

        def factory(base_url: str, api_key: str) -> Any:
            http = httpx2.AsyncClient(transport=transport)
            return AsyncOpenAI(
                base_url=base_url, api_key=api_key, http_client=http, max_retries=0
            )

        monkeypatch.setattr(model_openai, "_openai_sdk_client", factory)
        return self

    def install_anthropic(self, monkeypatch: pytest.MonkeyPatch) -> FakeHttp:
        from anthropic import AsyncAnthropic

        transport = httpx2.MockTransport(self)

        def factory(base_url: str, api_key: str) -> Any:
            http = httpx2.AsyncClient(transport=transport)
            return AsyncAnthropic(
                base_url=_anthropic_base_url(base_url),
                api_key=api_key,
                http_client=http,
                max_retries=0,
            )

        monkeypatch.setattr(model_anthropic, "_anthropic_sdk_client", factory)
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


def _async_chunks(chunks: list[bytes]) -> AsyncIterator[bytes]:
    async def gen() -> AsyncIterator[bytes]:
        for chunk in chunks:
            yield chunk

    return gen()


def _openai_sse(chunks: list[dict[str, Any]]) -> list[bytes]:
    frames = [f"data: {json.dumps(chunk)}\n\n".encode() for chunk in chunks]
    frames.append(b"data: [DONE]\n\n")
    return frames


def _sse(payload: dict[str, Any]) -> bytes:
    return f"event: {payload['type']}\ndata: {json.dumps(payload)}\n\n".encode()


def _entry(
    protocol: str = "openai",
    *,
    context_window: int | None = None,
) -> ModelEntry:
    return ModelEntry(
        id="prov/m-1",
        provider="prov",
        protocol=protocol,
        base_url="https://api.example.com/v1",
        model="m-1",
        api_key_path=Path("/cfg/k.env"),
        context_window=context_window,
    )


_TOOLS = [
    {"name": "Glob", "description": "Find files.", "parameters": {"type": "object"}},
]


async def _run_all(iterator: Any) -> list:
    events = []
    async for event in iterator:
        events.append(event)
    return events


# ---- extract_openai_usage ---------------------------------------------------------


def test_extract_openai_usage_reads_details_and_total() -> None:
    usage = {
        "prompt_tokens": 1200,
        "completion_tokens": 350,
        "total_tokens": 1550,
        "prompt_tokens_details": {"cached_tokens": 800},
        "completion_tokens_details": {"reasoning_tokens": 120},
    }
    out = extract_openai_usage(usage)
    assert out is not None
    assert out.input_tokens == 1200  # OpenAI prompt_tokens includes cached
    assert out.output_tokens == 350  # completion_tokens includes reasoning
    assert out.total_tokens == 1550
    assert out.cached_input_tokens == 800
    assert out.reasoning_tokens == 120
    assert out.cache_creation_input_tokens is None
    assert out.provider_reported is True


def test_extract_openai_usage_deepseek_style_top_level_fields() -> None:
    out = extract_openai_usage(
        {"prompt_tokens": 90, "completion_tokens": 10, "prompt_cache_hit_tokens": 70}
    )
    assert out is not None
    assert out.cached_input_tokens == 70
    assert out.total_tokens == 100


def test_extract_openai_usage_computes_missing_total() -> None:
    out = extract_openai_usage({"prompt_tokens": 5, "completion_tokens": 7})
    assert out is not None
    assert out.total_tokens == 12


def test_extract_openai_usage_rejects_garbage() -> None:
    assert extract_openai_usage(None) is None
    assert extract_openai_usage({}) is None
    assert extract_openai_usage({"prompt_tokens": -4}) is None
    assert extract_openai_usage({"prompt_tokens": True}) is None


# ---- extract_openai_responses_usage --------------------------------------------------


def test_extract_openai_responses_usage_reads_details_and_total() -> None:
    usage = {
        "input_tokens": 1200,
        "output_tokens": 350,
        "total_tokens": 1550,
        "input_tokens_details": {"cached_tokens": 800},
        "output_tokens_details": {"reasoning_tokens": 120},
    }
    out = extract_openai_responses_usage(usage)
    assert out is not None
    assert out.input_tokens == 1200  # Responses input_tokens includes cached
    assert out.output_tokens == 350  # output_tokens includes reasoning
    assert out.total_tokens == 1550
    assert out.cached_input_tokens == 800
    assert out.reasoning_tokens == 120
    assert out.cache_creation_input_tokens is None
    assert out.provider_reported is True


def test_extract_openai_responses_usage_computes_missing_total() -> None:
    out = extract_openai_responses_usage({"input_tokens": 5, "output_tokens": 7})
    assert out is not None
    assert out.total_tokens == 12
    assert out.cached_input_tokens is None
    assert out.reasoning_tokens is None


def test_extract_openai_responses_usage_rejects_garbage() -> None:
    assert extract_openai_responses_usage(None) is None
    assert extract_openai_responses_usage({}) is None
    assert extract_openai_responses_usage({"input_tokens": "many"}) is None
    partial = extract_openai_responses_usage({"input_tokens": True, "output_tokens": 3})
    assert partial is not None
    assert partial.input_tokens is None
    assert partial.output_tokens == 3
    assert extract_openai_responses_usage("usage") is None


# ---- extract_anthropic_usage --------------------------------------------------------


def test_extract_anthropic_usage_merges_start_and_delta() -> None:
    start = {
        "input_tokens": 100,
        "cache_read_input_tokens": 40,
        "cache_creation_input_tokens": 25,
        "output_tokens": 1,
    }
    delta = {"output_tokens": 77}
    out = extract_anthropic_usage(start, delta)
    assert out is not None
    assert out.input_tokens == 165  # 100 + 40 + 25
    assert out.output_tokens == 77
    assert out.total_tokens == 242
    assert out.cached_input_tokens == 40
    assert out.cache_creation_input_tokens == 25
    assert out.reasoning_tokens is None


def test_extract_anthropic_usage_snapshot_fallback() -> None:
    snapshot = {"input_tokens": 50, "output_tokens": 9}
    out = extract_anthropic_usage(None, None, snapshot)
    assert out is not None
    assert out.input_tokens == 50
    assert out.output_tokens == 9


def test_extract_anthropic_usage_empty() -> None:
    assert extract_anthropic_usage(None, None, None) is None


# ---- add_usage ----------------------------------------------------------------------


def test_add_usage_accumulates_and_recomputes_total() -> None:
    base = extract_openai_usage({"prompt_tokens": 10, "completion_tokens": 5})
    more = extract_openai_usage({"prompt_tokens": 7, "completion_tokens": 3})
    total = add_usage(base, more)
    assert total.input_tokens == 17
    assert total.output_tokens == 8
    assert total.total_tokens == 25
    assert total.provider_reported is True


def test_add_usage_ignores_unreported() -> None:
    base = TokenUsage(input_tokens=5, output_tokens=2, total_tokens=7, provider_reported=True)
    assert add_usage(base, None) == base
    assert add_usage(base, TokenUsage()) == base


# ---- estimate_history_tokens ----------------------------------------------------------


def test_estimate_history_tokens_counts_parts_and_overhead() -> None:
    history = [
        NeutralMessage(role="user", parts=(TextPart(text="abcd" * 10),)),
        NeutralMessage(
            role="assistant",
            parts=(ToolCallPart(call_id="c", name="Glob", arguments={}, raw_args="{}"),),
        ),
        NeutralMessage(
            role="tool",
            parts=(ToolResultPart(call_id="c", name="Glob", content="x" * 40),),
        ),
    ]
    assert estimate_history_tokens(history) > 3 * 4
    assert estimate_history_tokens([]) == 0


def test_estimate_history_tokens_cjk_is_denser() -> None:
    cjk = estimate_history_tokens([NeutralMessage(role="user", parts=(TextPart("啊" * 40),))])
    ascii_text = estimate_history_tokens(
        [NeutralMessage(role="user", parts=(TextPart("a" * 40),))]
    )
    assert cjk > ascii_text


# ---- resolve_context_window ------------------------------------------------------------


def test_resolve_context_window_prefers_config_entry(tmp_path: Path) -> None:
    entry = _entry(context_window=4096)
    assert resolve_context_window(entry) == (4096, "config")


def test_resolve_context_window_reads_local_catalog_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    document = {
        "prov": {
            "name": "Prov",
            "api": "https://api.example.com/v1",
            "models": {"m-1": {"limit": {"context": 128000}}},
        }
    }
    cache = tmp_path / "provider-catalog.json"
    cache.write_text(json.dumps({"fetched_at": 1.0, "catalog": document}), encoding="utf-8")
    monkeypatch.setattr(
        "snow_agent.core.provider_catalog.catalog_cache_path", lambda: cache
    )
    assert resolve_context_window(_entry()) == (128000, "catalog_cache")


def test_resolve_context_window_unknown_without_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "snow_agent.core.provider_catalog.catalog_cache_path",
        lambda: tmp_path / "missing.json",
    )
    assert resolve_context_window(_entry()) == (None, "unknown")


def test_resolve_context_window_survives_broken_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "provider-catalog.json"
    cache.write_text("not json {", encoding="utf-8")
    monkeypatch.setattr(
        "snow_agent.core.provider_catalog.catalog_cache_path", lambda: cache
    )
    assert resolve_context_window(_entry()) == (None, "unknown")


# ---- adapter: OpenAI --------------------------------------------------------------------


def test_openai_stream_sends_stream_options_and_captures_tail_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeHttp().install_openai(monkeypatch)
    chunks = [
        {"choices": [{"delta": {"content": "hi"}, "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        {
            "choices": [],
            "usage": {
                "prompt_tokens": 1200,
                "completion_tokens": 350,
                "total_tokens": 1550,
                "prompt_tokens_details": {"cached_tokens": 800},
                "completion_tokens_details": {"reasoning_tokens": 120},
            },
        },
    ]
    fake.responses.append(_openai_sse(chunks))
    events = asyncio.run(_run_all(build_adapter(_entry()).stream([], _TOOLS, "key-1")))
    body = json.loads(fake.requests[0].content)
    assert body["stream_options"] == {"include_usage": True}
    done = events[-1]
    assert isinstance(done, StreamDone)
    assert done.usage is not None
    assert done.usage.input_tokens == 1200
    assert done.usage.output_tokens == 350
    assert done.usage.cached_input_tokens == 800
    assert done.usage.reasoning_tokens == 120
    assert done.usage.provider_reported is True


def test_openai_stream_falls_back_once_when_gateway_rejects_stream_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeHttp().install_openai(monkeypatch)
    rejection = (
        400,
        json.dumps({"error": {"message": "Unknown parameter: 'stream_options'."}}).encode(),
    )
    fake.responses.append(rejection)
    fake.responses.append(
        _openai_sse([{"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}])
    )
    events = asyncio.run(_run_all(build_adapter(_entry()).stream([], [], "key-1")))
    assert len(fake.requests) == 2
    first = json.loads(fake.requests[0].content)
    second = json.loads(fake.requests[1].content)
    assert "stream_options" in first
    assert "stream_options" not in second
    assert any(isinstance(event, TextDelta) and event.text == "ok" for event in events)
    assert isinstance(events[-1], StreamDone)
    assert events[-1].usage is None  # fallback stream never reported usage


def test_openai_stream_propagates_other_400_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeHttp().install_openai(monkeypatch)
    fake.responses.append(
        (400, json.dumps({"error": {"message": "bad model id"}}).encode())
    )
    with pytest.raises(SnowError):
        asyncio.run(_run_all(build_adapter(_entry()).stream([], [], "key-1")))
    assert len(fake.requests) == 1


# ---- adapter: Anthropic ------------------------------------------------------------------


def test_anthropic_stream_merges_start_and_delta_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeHttp().install_anthropic(monkeypatch)
    fake.responses.append(
        [
            _sse(
                {
                    "type": "message_start",
                    "message": {
                        "role": "assistant",
                        "usage": {
                            "input_tokens": 100,
                            "cache_read_input_tokens": 40,
                            "cache_creation_input_tokens": 25,
                            "output_tokens": 1,
                        },
                    },
                }
            ),
            _sse(
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                }
            ),
            _sse(
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "hi"},
                }
            ),
            _sse({"type": "content_block_stop", "index": 0}),
            _sse(
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn"},
                    "usage": {
                        "output_tokens": 77, "output_tokens_details": {"thinking_tokens": 75},
                    },
                }
            ),
            _sse({"type": "message_stop"}),
        ]
    )
    events = asyncio.run(
        _run_all(build_adapter(_entry("anthropic")).stream([], _TOOLS, "key-1"))
    )
    done = events[-1]
    assert isinstance(done, StreamDone)
    assert done.usage is not None
    assert done.usage.input_tokens == 165
    assert done.usage.output_tokens == 77
    assert done.usage.reasoning_tokens == 75
    assert done.diagnostics()["reasoning_tokens"] == 75
    assert done.usage.total_tokens == 242
    assert done.usage.cached_input_tokens == 40
    assert done.usage.cache_creation_input_tokens == 25


def test_anthropic_stream_without_usage_yields_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeHttp().install_anthropic(monkeypatch)
    fake.responses.append(
        [
            _sse({"type": "message_start", "message": {"role": "assistant"}}),
            _sse(
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                }
            ),
            _sse(
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "hi"},
                }
            ),
            _sse({"type": "content_block_stop", "index": 0}),
            _sse({"type": "message_delta", "delta": {"stop_reason": "end_turn"}}),
            _sse({"type": "message_stop"}),
        ]
    )
    events = asyncio.run(
        _run_all(build_adapter(_entry("anthropic")).stream([], [], "key-1"))
    )
    assert isinstance(events[-1], StreamDone)
    assert events[-1].usage is None


# ---- loop integration -----------------------------------------------------------------


class FakeAdapter:
    """Scripted adapter matching the ModelAdapter surface for loop tests."""

    def __init__(self, script: list[Any]) -> None:
        self.script = list(script)

    async def stream(
        self,
        history: list[Any],
        tools: list[dict],
        api_key: str,
        *,
        thinking: Any = None,
    ) -> AsyncIterator[Any]:
        item = self.script.pop(0) if self.script else []
        if isinstance(item, BaseException):
            raise item
        for event in item:
            yield event


def _assistant_with_tool_call() -> NeutralMessage:
    return NeutralMessage(
        role="assistant",
        parts=(ToolCallPart(call_id="c1", name="Glob", arguments={}, raw_args="{}"),),
    )


def _make_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    script: list[Any],
    *,
    context_window: int | None = None,
) -> AgentSession:
    from snow_agent.core import agent_loop

    session = AgentSession(
        _entry(context_window=context_window), WorkspaceTools(tmp_path)
    )
    fake = FakeAdapter(script)
    monkeypatch.setattr(agent_loop, "build_adapter", lambda _entry, *_args: fake)
    session._adapter = fake  # built before the patch; swap directly
    return session, fake


def _collect(session: AgentSession) -> tuple[list, AgentSession]:
    async def drive() -> list:
        events = []
        async for event in session.run_turn("task", "key-1"):
            events.append(event)
        return events

    return asyncio.run(drive()), session


def test_loop_emits_usage_updated_and_turn_finished_usage(tmp_path, monkeypatch) -> None:
    script = [
        [
            TextDelta("answer"),
            AssistantDone(NeutralMessage(role="assistant", parts=(TextPart("answer"),))),
            StreamDone(
                usage=TokenUsage(
                    input_tokens=500, output_tokens=60, total_tokens=560,
                    provider_reported=True,
                )
            ),
        ]
    ]
    session, _ = _make_session(tmp_path, monkeypatch, script, context_window=10000)
    events, session = _collect(session)
    usage_events = [event for event in events if isinstance(event, UsageUpdated)]
    assert len(usage_events) == 1
    snapshot = usage_events[0].snapshot
    assert snapshot.context_tokens == 560
    assert snapshot.context_source == "provider"
    assert snapshot.context_ratio == pytest.approx(0.056)
    assert snapshot.session_usage.input_tokens == 500
    finished = events[-1]
    assert isinstance(finished, TurnFinished)
    assert finished.usage is not None
    assert finished.usage.session_turns == 1
    assert finished.usage.session_requests == 1
    assert session.needs_compaction() is False


def test_loop_estimates_context_when_provider_reports_no_usage(
    tmp_path, monkeypatch
) -> None:
    script = [
        [
            TextDelta("hello"),
            AssistantDone(NeutralMessage(role="assistant", parts=(TextPart("hello"),))),
            StreamDone(),
        ]
    ]
    session, _ = _make_session(tmp_path, monkeypatch, script)
    events, session = _collect(session)
    usage_events = [event for event in events if isinstance(event, UsageUpdated)]
    assert len(usage_events) == 1
    snapshot = usage_events[0].snapshot
    assert snapshot.context_source == "estimated"
    assert snapshot.context_tokens is not None and snapshot.context_tokens > 0
    assert snapshot.session_usage.provider_reported is False
    assert isinstance(events[-1], TurnFinished)


def test_loop_rollback_restores_context_but_keeps_spend(
    tmp_path, monkeypatch
) -> None:
    from snow_agent.core.model_messages import ToolCall as AdapterToolCall

    script = [
        [
            AdapterToolCall(call_id="c1", name="Glob", arguments={}),
            AssistantDone(_assistant_with_tool_call()),
            StreamDone(
                usage=TokenUsage(
                    input_tokens=500, output_tokens=60, total_tokens=560,
                    provider_reported=True,
                )
            ),
        ],
        SnowError("model_auth_failed", "bad key"),
    ]
    session, _ = _make_session(tmp_path, monkeypatch, script, context_window=10000)
    events, session = _collect(session)
    failed = events[-1]
    assert isinstance(failed, TurnFailed)
    assert failed.code == "model_auth_failed"
    usage = failed.usage
    assert usage is not None
    # Real spend survives the rollback; occupancy follows the rolled-back history.
    assert usage.session_usage.input_tokens == 500
    assert usage.session_usage.output_tokens == 60
    assert usage.session_requests == 1
    assert usage.context_tokens is None
    assert usage.context_source == "unknown"
    assert session.usage_snapshot == usage
    assert session.conversation_history == ()


def test_loop_usage_updated_per_sub_request_and_context_grows(
    tmp_path, monkeypatch
) -> None:
    from snow_agent.core.model_messages import ToolCall as AdapterToolCall

    script = [
        [
            AdapterToolCall(call_id="c1", name="Glob", arguments={}),
            AssistantDone(_assistant_with_tool_call()),
            StreamDone(
                usage=TokenUsage(input_tokens=500, output_tokens=60, provider_reported=True)
            ),
        ],
        [
            TextDelta("done"),
            AssistantDone(NeutralMessage(role="assistant", parts=(TextPart("done"),))),
            StreamDone(
                usage=TokenUsage(input_tokens=800, output_tokens=40, provider_reported=True)
            ),
        ],
    ]
    session, _ = _make_session(tmp_path, monkeypatch, script, context_window=10000)
    events, _session = _collect(session)
    usage_events = [event for event in events if isinstance(event, UsageUpdated)]
    assert len(usage_events) == 2
    assert usage_events[0].snapshot.context_tokens == 560
    assert usage_events[1].snapshot.context_tokens == 840
    finished = events[-1]
    assert isinstance(finished, TurnFinished)
    assert finished.usage is not None
    assert finished.usage.session_requests == 2
    assert finished.usage.session_usage.input_tokens == 1300
    assert finished.usage.turn_usage.input_tokens == 1300  # one turn, two requests


def test_loop_cancel_rolls_back_context(tmp_path, monkeypatch) -> None:
    from snow_agent.core.model_messages import ToolCall as AdapterToolCall

    def blocked_stream() -> Any:
        async def gen() -> AsyncIterator[Any]:
            yield TextDelta("partial")
            await asyncio.Event().wait()  # never set: the turn is cancelled

        return gen()

    session, _ = _make_session(
        tmp_path,
        monkeypatch,
        [
            [
                AdapterToolCall(call_id="c1", name="Glob", arguments={}),
                AssistantDone(_assistant_with_tool_call()),
            ],
            blocked_stream,
        ],
    )

    async def scenario() -> list:
        events = []
        async for event in session.run_turn("task", "key-1"):
            if isinstance(event, ToolCallFinished):
                session.cancel()
            events.append(event)
        return events

    events = asyncio.run(scenario())
    cancelled = events[-1]
    assert isinstance(cancelled, TurnCancelled)
    assert cancelled.usage is not None
    assert cancelled.usage.context_source == "unknown"  # pre-turn state restored
    assert cancelled.usage.session_requests >= 0
    assert session.conversation_history == ()


def test_missing_stream_events_do_not_reuse_prior_usage(tmp_path, monkeypatch):
    session, _ = _make_session(tmp_path, monkeypatch, [
        [TextDelta("first"), AssistantDone({"content": "first", "role": "assistant"}),
         StreamDone(TokenUsage(input_tokens=55, provider_reported=True))],
        [AssistantDone({"content": "second", "role": "assistant"})],
    ], context_window=10000)
    for _ in range(2):
        events, _session = _collect(session)
        assert isinstance(events[-1], TurnFinished)
    step = session.conversation_history[-1].request_metrics
    assert step.request_no == 1 and step.context_window == 10000
    assert step.first_event_ms is None and step.input_tokens is None


def test_loop_switch_model_recomputes_window(tmp_path, monkeypatch) -> None:
    script = [
        [
            TextDelta("answer"),
            AssistantDone(NeutralMessage(role="assistant", parts=(TextPart("answer"),))),
            StreamDone(usage=TokenUsage(input_tokens=560, output_tokens=0, provider_reported=True)),
        ]
    ]
    session, _ = _make_session(tmp_path, monkeypatch, script, context_window=10000)
    _events, session = _collect(session)
    assert session.usage_snapshot.context_window == 10000
    session.switch_model(_entry(context_window=500))
    snapshot = session.usage_snapshot
    assert snapshot.context_window == 500
    assert snapshot.context_ratio == pytest.approx(560 / 500)


def test_needs_compaction_thresholds(tmp_path, monkeypatch) -> None:
    script = [
        [
            TextDelta("answer"),
            AssistantDone(NeutralMessage(role="assistant", parts=(TextPart("answer"),))),
            StreamDone(usage=TokenUsage(input_tokens=810, output_tokens=0, provider_reported=True)),
        ]
    ]
    session, _ = _make_session(tmp_path, monkeypatch, script, context_window=1000)
    _events, session = _collect(session)
    assert session.needs_compaction() is True  # 810/1000 >= 0.8
    assert session.needs_compaction(0.9) is False


def test_needs_compaction_without_window_is_false(tmp_path, monkeypatch) -> None:
    script = [
        [
            TextDelta("answer"),
            AssistantDone(NeutralMessage(role="assistant", parts=(TextPart("answer"),))),
            StreamDone(usage=TokenUsage(input_tokens=810, output_tokens=0, provider_reported=True)),
        ]
    ]
    session, _ = _make_session(tmp_path, monkeypatch, script)
    _events, session = _collect(session)
    assert session.needs_compaction() is False


# ---- tracker units ------------------------------------------------------------------


def test_tracker_begin_and_finish_turn() -> None:
    tracker = SessionUsageTracker(context_window=1000, context_window_source="config")
    tracker.begin_turn()
    tracker.record_request(
        TokenUsage(input_tokens=300, output_tokens=100, total_tokens=400, provider_reported=True)
    )
    tracker.update_context([NeutralMessage(role="user", parts=(TextPart("x"),))])
    snapshot = tracker.finish_turn()
    assert snapshot.session_turns == 1
    assert snapshot.session_requests == 1
    assert snapshot.turn_usage.input_tokens == 300  # stays visible until the next turn
    assert snapshot.context_source == "provider"


def test_tracker_rollback_restores_pre_turn_context() -> None:
    tracker = SessionUsageTracker()
    tracker.begin_turn()
    tracker.record_request(TokenUsage(input_tokens=50, output_tokens=10, provider_reported=True))
    tracker.context_tokens = 60
    tracker.context_source = "provider"
    tracker.context_tokens = 60
    tracker.rollback_turn()
    assert tracker.context_tokens is None
    assert tracker.context_source == "unknown"
    assert tracker.session_usage.input_tokens == 50  # spend kept


def test_usage_to_dict_shape() -> None:
    snapshot = ContextUsageSnapshot(
        last_request=TokenUsage(input_tokens=10, output_tokens=5),
        turn_usage=TokenUsage(
            input_tokens=10, output_tokens=5, total_tokens=15, provider_reported=True
        ),
        session_usage=TokenUsage(
            input_tokens=10, output_tokens=5, total_tokens=15, provider_reported=True
        ),
        turn_requests=1,
        session_requests=1,
        session_turns=1,
        context_tokens=15,
        context_window=128000,
        context_ratio=15 / 128000,
        context_source="provider",
    )
    data = usage_to_dict(snapshot)
    assert data["input_tokens"] == 10
    assert data["output_tokens"] == 5
    assert data["total_tokens"] == 15
    assert data["requests"] == 1
    assert data["provider_reported"] is True
    assert data["context_tokens"] == 15
    assert data["context_window"] == 128000
    assert data["context_percent"] == 0.01
    assert data["context_source"] == "provider"


def test_empty_usage_dict_is_all_unknown() -> None:
    data = empty_usage_dict()
    assert data["provider_reported"] is False
    assert data["input_tokens"] is None
    assert data["context_tokens"] is None
    assert data["context_source"] == "unknown"


# ---- formatting -----------------------------------------------------------------------


def test_format_status_usage_badges() -> None:
    snapshot = ContextUsageSnapshot(
        last_request=None,
        turn_usage=TokenUsage(),
        session_usage=TokenUsage(
            input_tokens=12000, output_tokens=6200, total_tokens=18200, provider_reported=True
        ),
        turn_requests=2,
        session_requests=2,
        session_turns=1,
        context_tokens=12400,
        context_window=128000,
        context_ratio=12400 / 128000,
        context_source="provider",
    )
    badge = format_status_usage(snapshot)
    assert badge == ("12.4k/128k", "18.2k")


def test_format_status_usage_marks_estimates() -> None:
    snapshot = ContextUsageSnapshot(
        last_request=None,
        turn_usage=TokenUsage(),
        session_usage=TokenUsage(
            input_tokens=4200, output_tokens=0, total_tokens=4200, provider_reported=True
        ),
        turn_requests=1,
        session_requests=1,
        session_turns=1,
        context_tokens=4200,
        context_window=128000,
        context_ratio=4200 / 128000,
        context_source="estimated",
    )
    assert format_status_usage(snapshot) == ("~4.2k/128k", "4.2k")


def test_format_status_usage_unknown_window_keeps_used_tokens() -> None:
    snapshot = ContextUsageSnapshot(
        last_request=None,
        turn_usage=TokenUsage(),
        session_usage=TokenUsage(
            input_tokens=12400, output_tokens=5800, total_tokens=18200, provider_reported=True
        ),
        turn_requests=1,
        session_requests=1,
        session_turns=1,
        context_tokens=12400,
        context_window=None,
        context_ratio=None,
        context_source="provider",
    )
    # The badge never disappears: the window reads ``?`` until it is configured.
    assert format_status_usage(snapshot) == ("12.4k/?", "18.2k")


def test_format_status_usage_unmeasured_context_shows_totals_only() -> None:
    snapshot = ContextUsageSnapshot(
        last_request=None,
        turn_usage=TokenUsage(),
        session_usage=TokenUsage(
            input_tokens=12400, output_tokens=5800, total_tokens=18200, provider_reported=True
        ),
        turn_requests=1,
        session_requests=1,
        session_turns=1,
        context_tokens=None,
        context_window=None,
        context_ratio=None,
        context_source="unknown",
    )
    assert format_status_usage(snapshot) == (None, "18.2k")


def test_format_status_usage_hidden_before_first_request() -> None:
    snapshot = ContextUsageSnapshot(
        last_request=None,
        turn_usage=TokenUsage(),
        session_usage=TokenUsage(),
        turn_requests=0,
        session_requests=0,
        session_turns=0,
        context_tokens=0,
        context_window=128000,
        context_ratio=0.0,
        context_source="unknown",
    )
    assert format_status_usage(snapshot) == (None, None)


def test_format_run_usage_line_variants() -> None:
    line = format_run_usage_line(
        {
            "input_tokens": 1200,
            "output_tokens": 350,
            "total_tokens": 1550,
            "cached_input_tokens": 800,
            "reasoning_tokens": 120,
            "context_window": 128000,
            "context_tokens": 1550,
            "context_percent": 1.21,
            "provider_reported": True,
        }
    )
    assert line == (
        "usage: in 1,200 · out 350 · total 1,550 · cached 800 · reasoning 120"
        " · ctx 1.21% (1.6k/128k)"
    )
    assert format_run_usage_line({"provider_reported": False}) is None


def test_failure_usage_follows_any_request_not_only_summaries() -> None:
    empty = ContextUsageSnapshot(
        last_request=None, turn_usage=TokenUsage(), session_usage=TokenUsage(),
        turn_requests=0, session_requests=0, session_turns=0, context_tokens=None,
        context_window=None, context_ratio=None, context_source="unknown",
        summary_requests=0,
    )
    assert requested_usage(empty) is None
    assert requested_usage(None) is None
    charged = ContextUsageSnapshot(
        last_request=TokenUsage(input_tokens=3, output_tokens=4, total_tokens=7),
        turn_usage=TokenUsage(input_tokens=3, output_tokens=4, total_tokens=7),
        session_usage=TokenUsage(input_tokens=3, output_tokens=4, total_tokens=7, provider_reported=True),
        turn_requests=1, session_requests=1, session_turns=0, context_tokens=7,
        context_window=100, context_ratio=0.07, context_source="provider",
        summary_requests=0,
    )
    usage = requested_usage(charged)
    assert usage is not None and usage["requests"] == 1 and usage["summary"]["requests"] == 0
    details: dict = {}
    attach_requested_usage(details, charged)
    assert details["usage"]["total_tokens"] == 7

    class Session:
        usage_snapshot = charged

        async def run_turn(self, *_args, **_kwargs):
            yield TurnFailed("model_request_failed", "no", (), ())

    async def _run_failed() -> Any:
        entry = ModelEntry(
            id="local/test", provider="local", protocol="openai",
            base_url="http://127.0.0.1/v1", model="test", api_key_path=None, api_key="key",
        )
        rt = AgentRuntime.open(
            RuntimeSpec(
                capabilities=ONESHOT_CAPABILITIES,
                entry=entry,
                use_persistence=False,
                session_factory=lambda *_a, **_kw: Session(),
            )
        )
        try:
            rt.submit("task")
            return await rt.wait_for_completion()
        finally:
            await rt.close()

    outcome = asyncio.run(_run_failed())
    assert outcome.error is not None
    assert outcome.error.details["usage"]["requests"] == 1
    assert outcome.error.details["usage"]["summary"]["requests"] == 0


def test_request_metrics_field_set_is_unchanged() -> None:
    assert {item.name for item in fields(RequestMetrics)} == {
        "request_no", "model_ms", "tool_batch_ms", "tool_call_count", "tool_error_count",
        "estimated_input_tokens", "first_event_ms", "context_window", "input_tokens",
        "output_tokens", "reasoning_tokens", "cached_input_tokens",
        "cache_creation_input_tokens",
    }
