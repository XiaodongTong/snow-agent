"""Cancellation safety of the paired deltas emitted by AgentSession."""

import asyncio
from dataclasses import replace

import pytest

from snow_agent.core.agent_background import BackgroundNotification, format_background_notification
from snow_agent.core.agent_events import TextDelta, TurnCancelled, TurnFailed, TurnFinished
from snow_agent.core.agent_recovery import PendingRequest, Recovery
from snow_agent.core.agent_tools import FileChange
from snow_agent.core.errors import SnowError
from snow_agent.core.model_messages import TextDelta as StreamText
from snow_agent.core.model_messages import ToolCall, neutral_user_message
from test_agent_loop import _collect_visible, _final, _make_session, _tool_request


def test_resume_reuses_tool_and_partial_reply_and_rolls_back_new_steers(tmp_path, monkeypatch):
    write = ToolCall("w", "Write", {"file_path": "one", "content": "first"})
    session, adapter, _ = _make_session(tmp_path, monkeypatch, [
        _tool_request(write), [StreamText("some "), StreamText("progress")],
        [StreamText("again")], _final("done"),
    ])
    saved = []

    def persist(request, state, code):
        saved.append((request, state, code))

    async def cancel(text, pending=None):
        async for event in session.run_turn("task", "k", pending=pending, save_unfinished=persist):
            if isinstance(event, TextDelta) and event.text == text:
                assert saved[-1][1] == "running"
                if pending is None:
                    assert saved[-1][0].messages[-1].role == "tool"
                session.cancel()
        return event

    first = asyncio.run(cancel("progress"))
    assert isinstance(first, TurnCancelled) and not session.conversation_history
    request, state, code = saved[-1]
    assert state == "cancelled" and code is None
    assert [m.role for m in request.messages] == ["user", "assistant", "tool", "assistant"]
    assert request.messages[-1].display_text() == "some progress"
    assert request.files == (FileChange("one", "created"),)
    (tmp_path / "one").write_text("replacement")

    item = session.inbox.enqueue("discard me", "steer")
    second = asyncio.run(cancel("again", request))
    assert second.rolled_back_steers == (item,)
    assert second.files == request.files
    retry, state, code = saved[-1]
    assert retry.messages[:-1] == request.messages
    assert retry.messages[-1].display_text() == "again"
    assert not session.conversation_history

    session.inbox.enqueue("next step", "steer")
    events = _collect_visible(session.run_turn("task", "k", pending=retry, save_unfinished=persist))
    terminal = events[-1]
    assert isinstance(terminal, TurnFinished) and terminal.files == request.files
    history = adapter.requests[-1]["history"]
    assert len(adapter.requests) == 4
    assert [m["tool_call_id"] for m in history if m["role"] == "tool"] == ["w"]
    assert "interrupted" in history[-2]["content"] and history[-1]["content"] == "next step"
    assert session.conversation_history[:-1] == (*retry.messages, neutral_user_message("next step"))
    assert session.conversation_history[-1].display_text() == "done"
    assert (tmp_path / "one").read_text() == "replacement"


def test_success_after_quota_clears_recovery_before_next_failed_stream(tmp_path, monkeypatch):
    write = ToolCall("w", "Write", {"file_path": "one", "content": "content"})
    session, _, _ = _make_session(tmp_path, monkeypatch, [
        _tool_request(write), [StreamText("incomplete")],
    ])
    pending = PendingRequest(
        Recovery("budget"), (neutral_user_message("original"),), (), "original", "auto"
    )
    quota, saved = [], []
    monkeypatch.setattr("snow_agent.core.agent_transport_retry.RETRY_DELAYS_S", ())
    events = _collect_visible(session.run_turn(
        "original", "k", pending=pending, save_recovery=quota.append,
        save_unfinished=lambda *args: saved.append(args),
    ))
    assert isinstance(events[-1], TurnFailed) and events[-1].recovery is None
    assert not quota
    request, state, code = saved[-1]
    assert state == "failed" and code == "model_stream_interrupted"
    assert request.messages[-1].display_text() == "incomplete"
    assert request.messages[-2].parts[0].call_id == "w"
    assert request.files == (FileChange("one", "created"),)
    assert request.recovery is None and not session.conversation_history


@pytest.mark.parametrize("real_delivery", [True, False])
def test_resume_reclaims_only_authentic_background_input(tmp_path, monkeypatch, real_delivery):
    session, adapter, tools = _make_session(tmp_path, monkeypatch, [
        SnowError("model_auth_failed", "rejected"), _final("continued"), _final("after notice"),
    ])
    notice = BackgroundNotification("bg-1", "check", 100, 0, "passed", "", False, False, None, 10)
    prompt = format_background_notification(notice)
    saved = []
    try:
        _collect_visible(session.run_turn(
            prompt, "k", initial_notifications=(notice,),
            save_unfinished=lambda request, *_: saved.append(request),
        ))
        assert tools.background.pending_deliveries() == (notice,)
        pending = saved[-1]
        if not real_delivery:
            pending = replace(pending, messages=(neutral_user_message(prompt),))
        events = _collect_visible(session.run_turn(prompt, "k", pending=pending))
        assert isinstance(events[-1], TurnFinished)
        assert not tools.background.has_pending_deliveries
        assert len(adapter.requests) == (2 if real_delivery else 3)
        assert sum(m.display_text() == prompt for m in session.conversation_history) == (
            1 if real_delivery else 2
        )
    finally:
        tools.close()
