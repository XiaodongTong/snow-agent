"""Scripted models drive real pairing, recovery and termination boundaries."""

import asyncio

import pytest

from snow_agent.core.agent_events import (
    BackgroundNotificationDelivered,
    SteerInjected,
    ToolCallFinished,
    TurnCancelled,
    TurnFinished,
)
from snow_agent.core.agent_goal_verify import ReadOnlyAgentTools
from snow_agent.core.agent_loop import AgentSession
from snow_agent.core.agent_recovery import decode_pending, encode_pending
from snow_agent.core.agent_session_store import SessionStore
from snow_agent.core.model_messages import StreamDone, TokenUsage, ToolCall
from test_agent_loop import (
    _collect,
    _collect_visible,
    _final,
    _limited,
    _make_session,
    _tool_request,
)
from test_agent_tui_transcript import make_writer, strip_sgr


def request(i, name="Glob", **args):
    return _tool_request(ToolCall(str(i), name, args or {"pattern": f"absent-{i}"}))


def notes(events):
    return [e.result["note"] for e in events if isinstance(e, ToolCallFinished)
            and "stall_warning=" in e.result.get("note", "")]


@pytest.mark.parametrize("kind", ["same", "missing", "different_errors", "search", "sparse"])
def test_model_controls_repeated_tool_batches(tmp_path, monkeypatch, kind):
    (tmp_path / "a").write_text("result\n" * 70)
    script = []
    for i in range(64):
        if kind == "same":
            step = request(i, "Read", file_path="a", limit=2)
        elif kind in ("missing", "different_errors"):
            name = "missing" if kind == "missing" else f"missing-{i}"
            step = request(i, "Read", file_path=name)
        elif kind == "sparse" and i % 5 == 0:
            step = request(i, "Read", file_path="a", offset=i + 1, limit=1)
        else:
            step = request(i, "Grep", pattern=f"nohit-{i}")
        script.append(step)
    session, fake, _ = _make_session(tmp_path, monkeypatch, [*script, _final("done")])
    events = _collect(session)
    assert isinstance(events[-1], TurnFinished) and events[-1].reply == "done"
    assert len(fake.requests) == len(script) + 1 and not notes(events)
    assert all(r["tools"] == fake.requests[0]["tools"] for r in fake.requests)
    assert [m.role for m in session.conversation_history] == (
        ["user"] + ["assistant", "tool"] * len(script) + ["assistant"]
    )


def reads(tmp_path, *, pages=False, profile="rising", output_only=False):
    (tmp_path / "book").write_text("same\n" * 64)
    script = []
    for i in range(64):
        if pages:
            step = request(i, "Read", file_path="book", offset=i + 1, limit=1)
        else:
            (tmp_path / f"part-{i}").write_text(f"found {i}")
            step = request(i, "Read", file_path=f"part-{i}")
        cost = {
            "rising": 200 if i < 7 else 1100 + (i - 7) * 300,
            "stable": 6000,
            "plateau": 200 if i < 7 else 1800,
            "cheap": 200,
        }[profile]
        usage = TokenUsage(output_tokens=cost + 20, reasoning_tokens=None if output_only else cost,
                           provider_reported=True)
        script.append([*step, StreamDone(usage)])
    return [*script, _final("reviewed")]


@pytest.mark.parametrize("output_only", [False, True])
def test_expensive_exploration_even_when_every_file_is_new(tmp_path, monkeypatch, output_only):
    script = reads(tmp_path, output_only=output_only)
    session, fake, _ = _make_session(tmp_path, monkeypatch, script)
    events = _collect(session)
    assert events[-1].reply == "reviewed"
    assert len(fake.requests) == 65 and not notes(events)
    assert all(m.progress.advanced for m in session.conversation_history[:-1]
               if m.role == "assistant")


@pytest.mark.parametrize("profile", ["cheap", "stable", "plateau", "rising"])
def test_read_only_long_review_and_expensive_paging_finish(tmp_path, monkeypatch, profile):
    script = reads(tmp_path, pages=profile == "rising", profile=profile)
    base, fake, _ = _make_session(tmp_path, monkeypatch, script)
    session = AgentSession(base.entry, ReadOnlyAgentTools(tmp_path))
    events = _collect(session)
    assert isinstance(events[-1], TurnFinished) and events[-1].reply == "reviewed"
    assert len(fake.requests) == 65
    assert not notes(events)
    assert session.progress_snapshot.can_finish
    assert all({s["name"] for s in r["tools"]} == {"Read", "Glob", "Grep"} for r in fake.requests)


def test_edits_checks_and_fresh_evidence_across_long_turn(tmp_path, monkeypatch):
    script = reads(tmp_path)[:21]
    for i in range(12):
        script.extend([
            request(i, "Write", file_path="edited", content=str(i)),
            request(i, "Bash", command="pytest"),
            request(i, "Bash", command="pytest"),
        ])
    script.extend([request(i) for i in range(15)])
    script.extend([request(70, "Read", file_path="edited"), _final("done")])
    session, _, tools = _make_session(tmp_path, monkeypatch, script)
    execute = tools.execute
    codes = iter([1, 0] * 12)

    def check(name, args):
        if name == "Bash":
            return {"ok": True, "data": {"exit_code": next(codes)}}
        return execute(name, args)

    monkeypatch.setattr(tools, "execute", check)
    events = _collect(session)
    assert not notes(events) and events[-1].reply == "done"
    assert (tmp_path / "edited").read_text() == "11"
    assert session.progress_snapshot.current_passes and session.progress_snapshot.can_finish


@pytest.mark.parametrize("action", ["steer", "cancel", "delivery", "failed_delivery"])
def test_other_inputs_at_tool_boundary(tmp_path, monkeypatch, action):
    session, fake, tools = _make_session(tmp_path, monkeypatch, [
        *[request(i) for i in range(16)], _final("resumed"),
    ])
    bg = tools.background

    async def drive():
        events = []
        async for event in session.run_turn("task", "k"):
            events.append(event)
            if isinstance(event, ToolCallFinished) and event.call_id == "15":
                if action == "cancel":
                    session.cancel()
                elif action == "steer":
                    session.inbox.enqueue("direction", "steer")
                else:
                    bg.start_subagent("run-1")
                    deliver()
        return events

    def deliver():
        ok = action == "delivery"
        bg.finish_subagent("run-1", "explore", "completed" if ok else "failed",
                           {"ok": ok, "data": {"reply": "fresh"}}, deliver=True)

    events = asyncio.run(asyncio.wait_for(drive(), 3))
    if action == "cancel":
        assert isinstance(events[-1], TurnCancelled) and not session.conversation_history
    else:
        assert events[-1].reply == "resumed" and len(fake.requests) == 17
        if action == "steer":
            assert any(isinstance(e, SteerInjected) for e in events)
            assert session.progress_snapshot.batch == 0
        else:
            assert sum(isinstance(e, BackgroundNotificationDelivered) for e in events) == 1
            assert not bg.has_pending_deliveries
        assert fake.requests[-1]["history"][-1]["role"] == "user"


def test_quota_resume_persists_and_replays_answer_after_empty_searches(tmp_path, monkeypatch):
    from snow_agent.core.agent_sessions import SessionPersistenceController

    script = [
        *[request(i) for i in range(14)], _limited("budget"),
        request(14), request(15), _final("complete"),
    ]
    session, fake, _ = _make_session(tmp_path, monkeypatch, script)
    store = SessionStore(tmp_path)
    sid = "s-0123456789abcdef"
    controller = SessionPersistenceController(
        store=store, session_id=sid, cwd=str(tmp_path), entry=session.entry,
        thinking=None, lock=None, persisted=False, mode="run",
    )
    try:
        first = _collect_visible(controller.run_turn(session, "task", "k"))
        assert first[-1].recovery and controller.pending
        controller.pending = decode_pending(encode_pending(controller.pending))
        second = _collect_visible(controller.run_turn(session, "task", "k", resume=True))
        assert isinstance(second[-1], TurnFinished)
        controller.commit_finished_turn(session, user_text="task", reply=second[-1].reply)
        assert len(fake.requests) == 18 and not notes(second)
    finally:
        controller.close()
    loaded = store.load_session(sid, include_turns=True)
    assert loaded.pending is None and loaded.turn_count == 1 and len(loaded.messages) == 34
    assert loaded.messages[-1].progress.batch == 16
    writer, recorder = make_writer(width=120)
    writer.replay_session(sid, loaded.turns, total_turns=1, model_id=session.entry.id)
    assert "complete" in strip_sgr(recorder.text)


def test_multi_call_progress_and_failed_deliveries(tmp_path, monkeypatch):
    (tmp_path / "a").write_text("new evidence")
    pair = _tool_request(
        ToolCall("bad", "Read", {"file_path": "missing"}),
        ToolCall("good", "Read", {"file_path": "a"}),
    )
    session, _, tools = _make_session(tmp_path, monkeypatch, [
        *[request(i) for i in range(15)], pair, *[request(i) for i in range(6)],
        _final("done"), *[request(i) for i in range(64)], _final("reported"),
    ])
    assert _collect(session)[-1].reply == "done"

    async def drive():
        async for event in session.run_turn("another", "k"):
            if isinstance(event, ToolCallFinished):
                tools.background.finish_subagent(
                    event.call_id, "explore", "failed", {"ok": False}, deliver=True,
                )
        return event

    final = asyncio.run(drive())
    assert final.reply == "reported" and session.progress_snapshot.batch == 64
    assert not tools.background.has_pending_deliveries
