"""Always-on working context: assemble a call, never rewrite the transcript.

Locks three behaviors of the built-in agent loop:

- stored history is not replaced by a summary
- a later turn can still be answered from an early fact a sliding window
  would have dropped
- a call stays inside its token budget by omitting messages, which remain
  in the session transcript and in ``agent_sessions.sqlite3``
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from snow_agent.core import agent_loop
from snow_agent.core.agent_context import assemble_working_context, assembly_input_budget
from snow_agent.core.agent_loop import AgentSession, LoopLimits, TurnFinished
from snow_agent.core.agent_models import ModelEntry
from snow_agent.core.agent_session_store import SessionStore
from snow_agent.core.agent_tools import WorkspaceTools
from snow_agent.core.agent_usage import estimate_history_tokens
from snow_agent.core.model_messages import (
    AssistantDone,
    NeutralMessage,
    StreamDone,
    TextPart,
    ToolCallPart,
    ToolResultPart,
)
from snow_agent.core.model_messages import TextDelta as AdapterTextDelta

FACT = "The secret code is PURPLE-OTTER-19."
QUESTION = "What is the secret code?"
CJK_FACT = "秘密口令是青紫水獭。"
CJK_QUESTION = "秘密口令是什么？"


def _user(text: str) -> NeutralMessage:
    return NeutralMessage("user", (TextPart(text=text),))


def _assistant(text: str) -> NeutralMessage:
    return NeutralMessage("assistant", (TextPart(text=text),))


def _filler(index: int) -> tuple[NeutralMessage, NeutralMessage]:
    return (
        _user(f"Filler {index}: the weather is mild and the river is calm."),
        _assistant(f"Noted filler {index}."),
    )


def _texts(messages) -> list[str]:
    found: list[str] = []
    for message in messages:
        parts = message.parts if isinstance(message, NeutralMessage) else ()
        for part in parts:
            for attr in ("text", "content", "raw_args"):
                value = getattr(part, attr, None)
                if isinstance(value, str) and value:
                    found.append(value)
    return found


def _history_over_budget(budget: int, *, primer: str | None = None):
    """Fact, then enough irrelevant turns that the tail alone exceeds ``budget``."""
    fact_user = _user(FACT)
    fact_reply = _assistant("Acknowledged.")
    question = _user(QUESTION)
    fillers: list[NeutralMessage] = []
    index = 0
    while True:
        index += 1
        pair = _filler(index)
        fillers.extend(pair)
        tail = estimate_history_tokens([*fillers, question])
        if tail > budget and index > 3:
            break
    history: list[NeutralMessage] = []
    if primer is not None:
        history.append(_user(primer))
    history.extend((fact_user, fact_reply, *fillers, question))
    return history, fact_user, fillers


def test_unknown_budget_returns_the_same_messages() -> None:
    history = [_user("one"), _assistant("two")]
    assembled = assemble_working_context(history, budget_tokens=None)
    assert assembled.omitted_count == 0
    assert assembled.messages[0] is history[0]
    assert assembled.messages[1] is history[1]


def test_transcript_under_budget_is_not_rewritten() -> None:
    history = [_user(FACT), _assistant("Acknowledged."), _user(QUESTION)]
    budget = estimate_history_tokens(history)
    assembled = assemble_working_context(history, budget_tokens=budget)
    assert assembled.omitted_count == 0
    assert assembled.messages == tuple(history)
    assert all(left is right for left, right in zip(assembled.messages, history, strict=True))


def test_relevant_early_fact_is_kept_while_a_newer_filler_is_omitted() -> None:
    fact_cost = estimate_history_tokens([_user(FACT), _assistant("Acknowledged.")])
    budget = fact_cost * 4 + 80
    history, fact_user, fillers = _history_over_budget(budget)
    assert estimate_history_tokens(history) > budget

    assembled = assemble_working_context(history, budget_tokens=budget)

    assert assembled.estimated_tokens <= budget
    assert assembled.omitted_count > 0
    assert fact_user in assembled.messages
    assert FACT in _texts(assembled.messages)
    omitted = [message for message in fillers if message not in assembled.messages]
    assert omitted
    assert history.index(omitted[0]) > history.index(fact_user)
    assert all(message in history for message in omitted)
    assert history[history.index(fact_user)].parts[0].text == FACT


def test_primer_stays_when_it_fits_and_history_is_not_mutated() -> None:
    fact_cost = estimate_history_tokens([_user(FACT), _assistant("Acknowledged.")])
    budget = fact_cost * 4 + 80
    primer = "skill catalog stays pinned"
    history, _fact_user, fillers = _history_over_budget(budget, primer=primer)
    original = [message.parts[0].text for message in history]

    assembled = assemble_working_context(history, budget_tokens=budget, primer_count=1)

    assert assembled.estimated_tokens <= budget
    assert primer in _texts(assembled.messages)
    assert any(message not in assembled.messages for message in fillers)
    assert [message.parts[0].text for message in history] == original


def test_active_tool_exchange_stays_paired_when_fillers_are_omitted() -> None:
    fillers = [message for index in range(12) for message in _filler(index)]
    call = ToolCallPart(call_id="call-7", name="Read", arguments={"path": "n"}, raw_args="{}")
    history = [
        *fillers,
        _user("Read the notes."),
        NeutralMessage("assistant", (TextPart(text=""), call)),
        NeutralMessage(
            "tool",
            (ToolResultPart(call_id="call-7", name="Read", content="TOOL-MARKER-7"),),
        ),
    ]
    tail = history[-3:]
    budget = estimate_history_tokens(tail) + 10
    assert estimate_history_tokens(history) > budget

    assembled = assemble_working_context(history, budget_tokens=budget)

    assert assembled.estimated_tokens <= budget
    assert any(message not in assembled.messages for message in fillers)
    roles_and_ids = [
        (
            message.role,
            tuple(
                part.call_id
                for part in message.parts
                if isinstance(part, (ToolCallPart, ToolResultPart))
            ),
        )
        for message in assembled.messages
    ]
    assert ("assistant", ("call-7",)) in roles_and_ids
    assert ("tool", ("call-7",)) in roles_and_ids
    assert "TOOL-MARKER-7" in _texts(assembled.messages)
    assert fillers[0] in history
    assert fillers[0].parts[0].text.startswith("Filler 0:")


def test_steer_keeps_the_preceding_tool_exchange() -> None:
    fillers = [message for index in range(8) for message in _filler(index)]
    call = ToolCallPart(call_id="call-9", name="Read", arguments={}, raw_args="{}")
    history = [
        *fillers,
        _user("Read the notes."),
        NeutralMessage("assistant", (call,)),
        NeutralMessage(
            "tool",
            (ToolResultPart(call_id="call-9", name="Read", content="TOOL-MARKER-9"),),
        ),
        _user("Continue from the tool output."),
    ]
    tail = history[-4:]
    budget = estimate_history_tokens(tail)
    assembled = assemble_working_context(history, budget_tokens=budget)
    assert assembled.estimated_tokens <= budget
    blob = "\n".join(_texts(assembled.messages))
    assert "call-9" not in blob or "TOOL-MARKER-9" in blob
    assert "TOOL-MARKER-9" in blob
    assert any(message not in assembled.messages for message in fillers)


def test_oversized_message_is_clipped_only_on_the_copy() -> None:
    original = "A" * 20000
    message = _user(original)
    assembled = assemble_working_context([message], budget_tokens=40)
    assert assembled.estimated_tokens <= 40
    assert message.parts[0].text == original
    assert len(assembled.messages[0].parts[0].text) < len(original)


def test_short_token_alone_does_not_pull_an_earlier_turn() -> None:
    early = _user("Please run the backup.")
    reply = _assistant("Backup finished.")
    question = _user("run")
    fillers: list[NeutralMessage] = []
    index = 0
    budget = 180
    while estimate_history_tokens([*fillers, question]) <= budget or index < 4:
        index += 1
        fillers.extend(_filler(index))
    history = [early, reply, *fillers, question]
    assembled = assemble_working_context(history, budget_tokens=budget)
    assert early not in assembled.messages
    assert early in history
    assert assembled.estimated_tokens <= budget


def test_cjk_fact_is_retrieved_within_budget() -> None:
    fact = _user(CJK_FACT)
    reply = _assistant("好的。")
    question = _user(CJK_QUESTION)
    fact_cost = estimate_history_tokens([fact, reply])
    budget = fact_cost * 4 + 80
    fillers: list[NeutralMessage] = []
    index = 0
    while estimate_history_tokens([*fillers, question]) <= budget or index < 4:
        index += 1
        fillers.extend(
            (
                _user(f"第{index}条闲聊：今天天气很好，河水安静。"),
                _assistant(f"记下闲聊{index}。"),
            )
        )
    history = [fact, reply, *fillers, question]
    assembled = assemble_working_context(history, budget_tokens=budget)
    assert assembled.estimated_tokens <= budget
    assert CJK_FACT in _texts(assembled.messages)
    assert any(message not in assembled.messages for message in fillers)
    assert fact.parts[0].text == CJK_FACT


def test_assembly_input_budget_reserves_reply_headroom() -> None:
    assert assembly_input_budget(None) is None
    assert assembly_input_budget(0) is None
    assert assembly_input_budget(128000) == 128000 - 4096
    assert assembly_input_budget(800) == 800 - 100


class _RecallAdapter:
    """Answers with the early fact only when that fact is in the request."""

    def __init__(self) -> None:
        self.requests: list[tuple] = []

    async def stream(self, history, tools, api_key, *, thinking=None):
        del tools, api_key, thinking
        self.requests.append(tuple(history))
        blob = "\n".join(_texts(history))
        if "PURPLE-OTTER-19" in blob:
            text = "The secret code is PURPLE-OTTER-19."
        else:
            text = "I cannot find that."
        yield AdapterTextDelta(text)
        yield AssistantDone(_assistant(text))
        yield StreamDone()


def _entry(**kwargs: Any) -> ModelEntry:
    return ModelEntry(
        id="gpt-6-luna",
        provider="openai",
        protocol="openai",
        base_url="https://api.example.com/v1",
        model="gpt-6-luna",
        api_key_path=Path("/cfg/k.env"),
        **kwargs,
    )


def _run(session: AgentSession, task: str) -> list:
    async def drive() -> list:
        return [event async for event in session.run_turn(task, "key-1")]

    return asyncio.run(drive())


def test_session_answers_from_early_fact_without_rewriting_history(tmp_path: Path) -> None:
    fact_cost = estimate_history_tokens([_user(FACT), _assistant("Acknowledged.")])
    budget = fact_cost * 4 + 80
    stored, fact_user, fillers = _history_over_budget(budget)
    stored = stored[:-1]  # the question is the new turn, not the resumed transcript
    store = SessionStore(tmp_path / "config")
    session_id = "s-" + "ab" * 8
    store.commit_turn(
        session_id=session_id,
        cwd=str(tmp_path),
        model_id="gpt-6-luna",
        thinking=None,
        user_text=FACT,
        reply="Acknowledged.",
        files=[],
        delta_messages=stored,
    )
    loaded = store.load_session(session_id)
    assert FACT in _texts(loaded.messages)
    assert any(message.parts[0].text.startswith("Filler ") for message in loaded.messages)

    adapter = _RecallAdapter()
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(agent_loop, "build_adapter", lambda _entry: adapter)
    try:
        session = AgentSession(
            _entry(),
            WorkspaceTools(tmp_path),
            limits=LoopLimits(context_token_budget=budget),
            initial_history=loaded.messages,
        )
        events = _run(session, QUESTION)
    finally:
        monkeypatch.undo()

    finished = events[-1]
    assert isinstance(finished, TurnFinished)
    assert "PURPLE-OTTER-19" in finished.reply
    request = adapter.requests[0]
    assert estimate_history_tokens(request) <= budget
    assert FACT in _texts(request)
    request_texts = set(_texts(request))
    omitted = [
        message
        for message in loaded.messages
        if message.parts[0].text not in request_texts and message.role == "user"
    ]
    assert omitted
    stored_texts = _texts(session.history)
    assert FACT in stored_texts
    assert all(message.parts[0].text in stored_texts for message in omitted)
    assert all(message.parts[0].text in stored_texts for message in fillers)
    assert not any(text.lower().startswith("summary of") for text in stored_texts)
    assert session.history_len == len(loaded.messages) + 2

    again = store.load_session(session_id)
    assert [message.parts[0].text for message in again.messages] == [
        message.parts[0].text for message in loaded.messages
    ]
    assert fact_user.parts[0].text == FACT


def test_model_window_omits_without_deleting(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    window = 800
    budget = assembly_input_budget(window)
    assert budget is not None
    _history, _fact, fillers = _history_over_budget(budget)
    # Drop the synthetic question; run_turn appends its own user message.
    prior = [message for message in _history if message.parts[0].text != QUESTION]
    adapter = _RecallAdapter()
    monkeypatch.setattr(agent_loop, "build_adapter", lambda _model: adapter)
    session = AgentSession(
        _entry(context_window=window),
        WorkspaceTools(tmp_path),
        initial_history=prior,
    )
    events = _run(session, QUESTION)
    assert isinstance(events[-1], TurnFinished)
    assert "PURPLE-OTTER-19" in events[-1].reply
    request = adapter.requests[0]
    assert estimate_history_tokens(request) <= budget
    assert any(message.parts[0].text not in set(_texts(request)) for message in fillers)
    assert all(message.parts[0].text in _texts(session.history) for message in fillers)
    assert json.dumps({"summary": True}) not in _texts(session.history)
