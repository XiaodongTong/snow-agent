"""Progress at the live loop's safe boundaries and across recovery."""

import asyncio
import json
from dataclasses import replace

from snow_agent.core.agent_background import BackgroundNotification
from snow_agent.core.agent_loop import ToolCallFinished, TurnCancelled, TurnFailed, TurnFinished
from snow_agent.core.agent_recovery import decode_pending, encode_pending
from snow_agent.core.agent_session_codec import deserialize_message, serialize_message
from snow_agent.core.model_messages import ToolCall
from test_agent_loop import (
    _collect,
    _collect_visible,
    _enqueue_during_tool,
    _final,
    _limited,
    _make_session,
    _tool_request,
)


def steps(session):
    return [m.progress for m in session.conversation_history if m.role == "assistant"]


def test_reads_pages_search_equivalence_and_failure_refs(tmp_path, monkeypatch):
    (tmp_path / "a").write_text("one\none\ntwo\n")
    first = ToolCall("1", "Read", {"file_path": "a", "offset": 1, "limit": 1})
    same = ToolCall("2", "Read", {"path": "./a", "limit": 1})
    page = ToolCall("3", "Read", {"file_path": "a", "offset": 2, "limit": 1})
    missing = ToolCall("4", "Read", {"file_path": "secret"})
    searches = [ToolCall(str(i), "Grep", {"pattern": pattern})
                for i, pattern in enumerate(["absent", "other", "one", "^one", "two"])]
    session, fake, _ = _make_session(tmp_path, monkeypatch, [
        _tool_request(first, same, page),
        _tool_request(*searches),
        _tool_request(missing), _tool_request(missing),
        _final("answer"), _tool_request(first), _final("new answer"),
    ])
    assert isinstance(_collect(session)[-1], TurnFinished)
    pages, hits, failure, retry, final = steps(session)
    assert pages.new_evidence == (2, 4)
    assert pages.repeated == (3,) and pages.repeat_sources == (2,)
    assert hits.empty_searches == (6, 7)
    assert hits.repeated == (7, 9) and hits.repeat_sources == (6, 8)
    assert hits.new_evidence == (8, 10)
    assert failure.failures == (12,) and not failure.advanced
    assert retry.failures == retry.repeated_failures == (14,)
    assert retry.repeat_sources == (12,) and retry.remaining == ("answer",)
    assert final.batch == 4 and final.last_advance == 10 and final.answer == 15
    assert final.can_finish and final.public()["acceptance"] == "unknown"
    assert session.progress_snapshot == final
    assert all("progress" not in msg for req in fake.requests for msg in req["history"])
    _collect(session)
    fresh = steps(session)[-2]
    assert fresh.scope == 16 and fresh.batch == 1 and fresh.new_evidence == (18,)


def test_changes_noops_and_check_validity(tmp_path, monkeypatch):
    write = ToolCall("w", "Write", {"file_path": "a", "content": "one"})
    edit = ToolCall("e", "Edit", {"file_path": "a", "old_string": "one", "new_string": "two"})
    read = ToolCall("r", "Read", {"file_path": "a"})
    check = ToolCall("c", "Bash", {"command": "python -m pytest"})
    silent = ToolCall("s", "Bash", {"command": "true"})
    session, _, tools = _make_session(tmp_path, monkeypatch, [
        _tool_request(silent), _tool_request(write, read), _tool_request(write, read),
        _tool_request(check), _tool_request(check), _tool_request(check),
        _tool_request(edit, read), _tool_request(check), _tool_request(check), _final("done"),
    ])
    original = tools.execute
    codes = iter([1, 1, 0, 0, 0])

    def execute(name, params):
        if params == check.arguments:
            return {"ok": True, "data": {"exit_code": next(codes), "stdout": "tests"}}
        return original(name, params)

    monkeypatch.setattr(tools, "execute", execute)
    _collect(session)
    idle, created, noop, bad, again, passed, changed, rerun, repeat, final = steps(session)
    assert not idle.advanced
    assert created.changes == (4,) and created.new_evidence == (5,)
    assert noop.unchanged == (7,) and noop.repeated == (8,) and not noop.advanced
    assert bad.failures == bad.checks_failed == bad.checks_due == (10,)
    assert again.repeated_failures == (12,) and not again.advanced
    assert passed.checks_passed == passed.current_passes == (14,) and not passed.checks_due
    assert changed.changes == (16,) and changed.new_evidence == (17,)
    assert changed.checks_due == (14,) and not changed.current_passes
    assert changed.remaining == ("answer", "recheck", "verify_changes")
    assert rerun.advanced and not rerun.checks_due
    assert not repeat.advanced and repeat.repeat_sources == (19,)
    assert final.last_change == 16 and final.last_advance == 19 and final.can_finish
    assert final.public()["acceptance"] == "unknown"


def test_steer_restarts_comparison_without_erasing_changes(tmp_path, monkeypatch):
    write = ToolCall("w", "Write", {"file_path": "a", "content": "x"})
    read = ToolCall("r", "Read", {"file_path": "a"})
    session, _, tools = _make_session(tmp_path, monkeypatch, [
        _tool_request(write, read), _tool_request(read), _final("answered"),
    ])
    _enqueue_during_tool(session, tools, monkeypatch, ("new task", "steer"), ("later", "queue"))
    _collect(session)
    before, after, final = steps(session)
    assert before.scope == 0 and after.scope == 4 and after.batch == 1
    assert after.new_evidence == (6,) and final.last_change == 2
    assert final.answer == 7 and not final.can_finish and final.remaining == ("verify_changes",)


def test_recovery_replays_evidence_and_cancellation_restores_snapshot(tmp_path, monkeypatch):
    (tmp_path / "a").write_text("private result")
    read = ToolCall("r", "Read", {"file_path": "a"})
    session, _, _ = _make_session(tmp_path, monkeypatch, [
        _tool_request(read), _limited("budget"),
        _tool_request(read), _final("answer"), _tool_request(read), _tool_request(read),
    ])
    saved = []
    events = _collect_visible(session.run_turn("task", "k", save_recovery=saved.append))
    assert isinstance(events[-1], TurnFailed)
    assert not session.conversation_history and not session.progress_snapshot.advanced
    pending = decode_pending(encode_pending(saved[-1]))
    assert pending.messages[1].progress.new_evidence == (2,)
    _collect_visible(session.run_turn("task", "k", pending=pending))
    first, second, final = steps(session)
    assert first.batch == 1 and second.batch == 2 and second.repeat_sources == (2,)
    assert second.repeated == (4,) and final.last_advance == 2

    async def cancel():
        async for event in session.run_turn("new", "k"):
            if isinstance(event, ToolCallFinished) and session.progress_snapshot.batch:
                assert session.progress_snapshot.new_evidence == (8,)
                session.cancel()
        return event

    assert isinstance(asyncio.run(cancel()), TurnCancelled)
    assert session.progress_snapshot == final and steps(session) == [first, second, final]


def test_background_check_requires_delivery_and_fresh_run(tmp_path, monkeypatch):
    check = ToolCall("c", "Bash", {"command": "pytest", "background": True})
    write = ToolCall("w", "Write", {"file_path": "a", "content": "x"})
    session, _, tools = _make_session(tmp_path, monkeypatch, [
        _tool_request(check, write), _final("early"), _final("later"),
    ])
    original = tools.execute

    def execute(name, params):
        if name == "Bash":
            return {"ok": True, "data": {"backgrounded": True, "command_id": "bg-1"}}
        return original(name, params)

    monkeypatch.setattr(tools, "execute", execute)
    _collect(session)
    launch, early = steps(session)
    assert launch.pending_tools == early.pending_tools == (2,)
    assert early.answer == 4 and "tool_results" in early.remaining
    notification = BackgroundNotification("bg-1", "pytest", 1, 0, "", "", False, False, None, 10)
    _collect_visible(session.run_turn("notification", "k", initial_notifications=(notification,)))
    delivered = session.conversation_history[5].progress
    assert delivered.delivery_for == 2 and delivered.deliveries == (5,)
    assert not delivered.pending_tools and not delivered.advanced
    assert delivered.checks_passed == delivered.checks_due == (5,)
    assert not session.progress_snapshot.can_finish


def test_progress_metadata_is_optional_and_excluded_from_digest(tmp_path, monkeypatch):
    session, _, _ = _make_session(tmp_path, monkeypatch, [_final("private answer")])
    _collect(session)
    msg = session.conversation_history[-1]
    assert serialize_message(msg, include_metrics=False) == serialize_message(
        replace(msg, progress=None), include_metrics=False
    )
    doc = json.loads(serialize_message(msg))
    assert "private" not in json.dumps(doc["progress"])
    doc["progress"]["unknown"] = "private"
    assert deserialize_message(json.dumps(doc)).progress == msg.progress
    doc["progress"]["changes"] = ["private"]
    assert deserialize_message(json.dumps(doc)).progress is None


def test_reopened_pending_command_is_closed_and_needs_another_check(tmp_path, monkeypatch):
    from snow_agent.core.agent_session_store import LoadedSession, SessionStore
    from snow_agent.core.agent_sessions import SessionPersistenceController

    check = ToolCall("c", "Bash", {"command": "pytest", "background": True})
    session, _, tools = _make_session(tmp_path, monkeypatch, [
        _tool_request(check), _limited("budget"), _final("answer"),
    ])
    monkeypatch.setattr(tools, "execute", lambda *_: {
        "ok": True, "data": {"backgrounded": True, "command_id": "bg-1"},
    })
    saved = []
    _collect_visible(session.run_turn("task", "k", save_recovery=saved.append))
    loaded = LoadedSession(
        "s-0123456789abcdef", str(tmp_path), session.entry.id, None, None, None, 0, 0,
        "", "", pending=decode_pending(encode_pending(saved[-1])),
    )
    controller = SessionPersistenceController(
        store=SessionStore(tmp_path), session_id=loaded.session_id, cwd=str(tmp_path),
        entry=session.entry, thinking=None, lock=None, persisted=True, mode="chat", loaded=loaded,
    )
    _collect_visible(controller.run_turn(session, "task", "k", resume=True))
    closure = session.conversation_history[3].progress
    assert closure.closed_tools == (2,) and not closure.pending_tools
    final = session.progress_snapshot
    assert final.batch == 1 and final.scope == 0
    assert final.checks_due == (2,) and final.remaining == ("recheck",)


def test_web_search_new_hits_and_empty_results(tmp_path, monkeypatch):
    calls = [ToolCall(str(i), "WebSearch", {"query": str(i)}) for i in range(5)]
    session, _, tools = _make_session(tmp_path, monkeypatch, [
        _tool_request(*calls), _final(""),
    ])
    a, b = {"url": "https://a.test"}, {"url": "https://b.test"}
    hits = iter([[], [], [a], [a, b], [b, a]])
    monkeypatch.setattr(tools, "execute", lambda name, params: {
        "ok": True, "data": {"query": params["query"], "results": next(hits)},
    })
    _collect(session)
    search, final = steps(session)
    assert search.empty_searches == (2, 3) and search.repeated == (3, 6)
    assert search.new_evidence == (4, 5)
    assert not final.can_finish and final.remaining == ("answer",)


def test_goal_judgment_fields_update_advanced_acceptance_and_decode():
    from snow_agent.core.agent_progress_state import ProgressSnapshot

    # Unrelated newly read files do not count as advancing toward the goal.
    off_goal = ProgressSnapshot(
        scope=0, batch=2, last_advance=2, new_evidence=(4,),
        off_goal_evidence=(4,), acceptance="ready", goal_relation="unrelated", goal_insights=1,
    )
    assert not off_goal.advanced and not off_goal.advance_refs
    assert off_goal.public()["acceptance"] == "ready"
    assert off_goal.remaining == ("answer",) and not off_goal.can_finish

    # Candidate answer lacking key evidence cannot finish.
    premature = ProgressSnapshot(
        scope=0, batch=1, answer=3, acceptance="insufficient", goal_relation="no_new_info",
    )
    assert premature.remaining == ("evidence",) and not premature.can_finish
    assert premature.public()["acceptance"] == "insufficient"

    # Hypothesis elimination counts as goal-directed progress even without raw file reads.
    elim = ProgressSnapshot(
        scope=0, batch=3, empty_searches=(6,), acceptance="insufficient",
        goal_relation="hypothesis_eliminated", goal_insights=2,
    )
    assert elim.advanced and elim.goal_insights == 2

    # Round-trip decode accepts new fields, stays backward-compatible when omitted,
    # and rejects invalid enum values.
    payload = json.loads(json.dumps(off_goal.public()))
    assert ProgressSnapshot.decode(payload) == off_goal
    legacy = {
        k: v for k, v in payload.items()
        if k not in {"acceptance", "goal_relation", "off_goal_evidence", "goal_insights"}
    }
    decoded_legacy = ProgressSnapshot.decode(legacy)
    assert decoded_legacy is not None and decoded_legacy.acceptance == "unknown"
    assert ProgressSnapshot.decode({**payload, "acceptance": "bogus"}) is None
    assert ProgressSnapshot.decode({**payload, "goal_relation": "bogus"}) is None
