"""Model-view compaction across steps, session transactions and frontends."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from dataclasses import replace

import pytest

from _agent_tui_harness import make_app, make_entries, wait_until
from _platform_checks import assert_private
from snow_agent.cli.app import run_cli
from snow_agent.core import agent_loop
from snow_agent.core.agent_capability_tools import AgentTools
from snow_agent.core.agent_context import cut_points, prepare_request
from snow_agent.core.agent_events import (
    BackgroundNotificationDelivered,
    CompactionProgress,
    SteerInjected,
    TurnCancelled,
    TurnFailed,
    TurnFinished,
    UsageUpdated,
)
from snow_agent.core.agent_goal import GoalCriteria, GoalWorkerEvent
from snow_agent.core.agent_goal_verify import ReadOnlyAgentTools
from snow_agent.core.agent_loop import AgentSession
from snow_agent.core.agent_plan import PLAN, PLAN_MODE_DIRECTIVE
from snow_agent.core.agent_session_store import SessionStore
from snow_agent.core.agent_sessions import SessionPersistenceController
from snow_agent.core.agent_summary import FIELDS
from snow_agent.core.agent_tools import WorkspaceTools
from snow_agent.core.errors import SnowError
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
    ThinkingDelta,
    ThinkingPart,
    TokenUsage,
    ToolCall,
    ToolCallPart,
    neutral_user_message,
)
from snow_agent.core.model_transport import ModelLimitError, context_overflow
from test_agent_context import ANSWER, ENTRY, SCHEMA, USER, _batch, _result, _run
from test_agent_goal import _drive, make_machine
from test_model_stream_transport import _chat_chunk, _loopback, _QuietHandler, _sse

SUMMARY_USAGE = TokenUsage(100, 20, 120, provider_reported=True)
WORK_USAGE = TokenUsage(40, 10, 50, provider_reported=True)
UNKNOWN = replace(ENTRY, context_window=None)
SID = "s-1234567890abcdef"


def answer(text):
    return NeutralMessage("assistant", (TextPart(text),))


def summary(end, marker="saved-fact"):
    return json.dumps({**dict.fromkeys(FIELDS, ""), "through": end, "decisions": marker})


def statuses(events):
    return [e.status for e in events if isinstance(e, CompactionProgress)]


def history(size=3200):
    return (USER, answer("e" * size), neutral_user_message("corrected"), ANSWER)


class Tools(WorkspaceTools):
    def __init__(self, path):
        super().__init__(path)
        self.calls = []

    def schemas(self):
        return [SCHEMA]

    def execute(self, name, arguments):
        self.calls.append(arguments["path"])
        return {"ok": True, "data": {"lines": [{"line": 1, "text": "x" * 2200}]}}


class Script:
    def __init__(self, batches=0):
        self.requests = []
        self.summaries = []
        self.batches = batches
        self.bad = {}
        self.fail = {}
        self.hook = None
        self.usage = WORK_USAGE
        self.reply = "done"

    async def stream(self, messages, tools, key, *, thinking=None):
        if not tools:
            assert messages[0].role == "system" and len(messages) == 2
            data = json.loads(messages[1]["content"])
            self.summaries.append(data)
            n = len(self.summaries)
            if self.hook:
                await self.hook()
            previous = data["previous"]
            proposed = summary(data["through"], f"saved-fact-{n}")
            if previous:
                proposed = json.dumps({
                    "base": previous["through"], "through": data["through"],
                    "changes": {"decisions": f"{previous['decisions']}\nsaved-fact-{n}"},
                })
            value = self.bad.get(n, proposed)
            if isinstance(value, Exception):
                raise value
            if value == "tool":
                yield ToolCall("bad", "Write", {})
            yield ThinkingDelta("private-thought")
            yield TextDelta(value)
            yield AssistantDone(answer(value))
            yield StreamDone(usage=SUMMARY_USAGE)
            return
        self.requests.append((messages, tools))
        n = len(self.requests)
        if n in self.fail:
            if self.fail[n] == "partial":
                yield TextDelta("partial")
                raise context_overflow()
            raise self.fail[n]
        if n <= self.batches:
            parts = [
                ThinkingPart("hidden", "signature"),
                RedactedThinkingPart("redacted-opaque"),
                OpaqueReasoningPart({"private": "encrypted"}, "anthropic"),
            ]
            for suffix in ("a", "b"):
                cid = f"{n}{suffix}"
                args = {"path": cid}
                parts.append(ToolCallPart(cid, "Read", args, json.dumps(args)))
                yield ToolCall(cid, "Read", args)
            yield AssistantDone(NeutralMessage("assistant", tuple(parts)))
        else:
            yield TextDelta(self.reply)
            yield AssistantDone(answer(self.reply))
        yield StreamDone(usage=self.usage)


def session(tmp_path, script, entry=UNKNOWN, initial=(), **kwargs):
    result = AgentSession(entry, Tools(tmp_path), initial_history=initial, **kwargs)
    result._adapter = script
    return result


async def collect(stream):
    return [e async for e in stream]


def manual(s, controller=None):
    save = None if controller is None else lambda c: controller.save_checkpoint(s, c)
    return asyncio.run(collect(s.compact("key", save=save)))


def test_long_turn_and_followups_keep_original_constraints_and_batches(tmp_path):
    model = Script(4)
    s = session(tmp_path, model, replace(ENTRY, context_window=2400), primer="live-workspace")

    async def during_summary():
        model.hook = None
        s.inbox.enqueue("new constraint", "steer")
        s.inbox.enqueue("queued")
        s.background.finish_subagent("bg", "explore", "completed", {"text": "result"}, deliver=True)

    model.hook = during_summary
    events = _run(s, "keep original goal")
    assert isinstance(events[-1], TurnFinished) and events[-1].reply == "done"
    assert statuses(events) == ["started", "completed"] * 3
    assert sum(isinstance(e, SteerInjected) for e in events) == 1
    assert sum(isinstance(e, BackgroundNotificationDelivered) for e in events) == 1
    assert len(s.inbox.pending_queues) == 1
    assert len(model.requests) == 5
    completed = next(
        i
        for i, e in enumerate(events)
        if isinstance(e, CompactionProgress) and e.status == "completed"
    )
    assert isinstance(events[completed + 1], UsageUpdated)
    assert events[completed + 1].snapshot.context_source == "estimated"
    assert s._tools.calls == [f"{i}{j}" for i in range(1, 5) for j in "ab"]
    for i, (messages, tools) in enumerate(model.requests[2:], 1):
        text = "\n".join(m["content"] or "" for m in messages)
        assert text.count("Snow history summary") == text.count("live-workspace") == 1
        assert text.count("keep original goal") == text.count("new constraint") == 1
        assert all(f"saved-fact-{n}" in text for n in range(1, i + 1))
        assert cut_points(messages) and tools == (SCHEMA,)
        assert [m["tool_call_id"] for m in messages if m.role == "tool"] == [
            f"{i + 1}a",
            f"{i + 1}b",
        ]
    assert "Background Subagent Completed: bg" in str(model.requests[2])
    assert s.usage_snapshot.session_usage.total_tokens == 5 * 50 + 3 * 120
    assert s.usage_snapshot.summary_usage.total_tokens == 360
    assert s.usage_snapshot.last_request == WORK_USAGE
    assert s.usage_snapshot.context_tokens == 50
    assert s.usage_snapshot.session_requests == 8
    prior = s.conversation_history
    model.batches = 6
    assert isinstance(_run(s, "follow up")[-1], TurnFinished)
    assert s.conversation_history[: len(prior)] == prior
    assert len(model.summaries) >= 4
    start = 0
    for n, data in enumerate(model.summaries):
        assert [r[0] for r in data["records"]] == list(range(start, data["through"]))
        assert data["through"] in cut_points(s.conversation_history)
        if n:
            assert data["previous"]["through"] == start
        start = data["through"]
    assert s.checkpoint.end == start
    assert all(
        x not in str(model.summaries)
        for x in (
            "hidden",
            "signature",
            "redacted-opaque",
            "encrypted",
            "live-workspace",
        )
    )
    assert "keep original goal" in str(model.requests[-1])
    assert "new constraint" in str(model.requests[-1])
    assert "saved-fact" not in str(s.conversation_history)


def test_soft_boundary_actual_usage_unknown_and_model_switch(tmp_path, monkeypatch):
    model = Script()
    original = (
        USER,
        NeutralMessage(
            "assistant",
            (
                ThinkingPart("h" * 1200),
                TextPart("e" * 3200),
            ),
        ),
        *history()[2:],
    )
    size = prepare_request(
        (*original, USER), [SCHEMA], primer_count=0, context_window=None
    ).budget.input_tokens
    window = (size * 5) // 4
    s = session(tmp_path, model, replace(ENTRY, context_window=window + 2), original)
    _run(s, "inspect")
    assert not model.summaries
    s = session(tmp_path, model, replace(ENTRY, context_window=window), original)
    assert statuses(_run(s, "inspect")) == ["started", "completed"]
    assert s.checkpoint and s.usage_snapshot.session_requests == 2
    model = Script()
    s = session(tmp_path, model, initial=original)
    _run(s, "inspect")
    assert not model.summaries and s.usage_snapshot.context_ratio is None
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_: model)
    s.switch_model(replace(ENTRY, context_window=window))
    model.usage = None
    events = _run(s, "next")
    assert statuses(events)[-1] == "completed"
    assert s.usage_snapshot.context_source == "estimated"
    assert s.usage_snapshot.context_tokens < size // 2
    s.switch_model(ENTRY)
    s._usage_tracker.context_tokens = 6400
    model.reply = "r" * 1600
    _run(s, "another")
    s._usage_tracker.context_tokens = 6400
    assert statuses(_run(s, "next"))[-1] == "completed"


@pytest.mark.parametrize("failure", [None, "partial", "twice", "giant"])
def test_explicit_overflow_one_smaller_retry_only(tmp_path, failure):
    model = Script(batches=1 if failure != "giant" else 0)
    model.fail[2] = context_overflow()
    if failure == "twice":
        model.fail[3] = context_overflow()
    if failure == "partial":
        model.fail[2] = "partial"
    if failure == "giant":
        model.fail[1] = context_overflow()
    s = session(tmp_path, model, initial=history() if failure != "giant" else ())
    events = _run(s, "y" * 6000)
    assert len(model.summaries) == (0 if failure in ("partial", "giant") else 1)
    assert len(model.requests) == {"partial": 2, "giant": 1}.get(failure, 3)
    assert len(s._tools.calls) == (0 if failure == "giant" else 2)
    if failure:
        assert isinstance(events[-1], TurnFailed) and events[-1].code == "model_context_overflow"
        assert not s.checkpoint
    else:
        assert isinstance(events[-1], TurnFinished)
        assert "y" * 6000 in str(model.requests[-1])
        assert "x" * 2200 in str(model.requests[-1])


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "{}",
        "tool",
        summary(99),
        summary(2, ""),
        summary(2, "r" * 3100),
        ModelLimitError(LimitSignal("budget"), ENTRY, 429),
    ],
)
def test_rejected_summary_not_billed_twice_or_saved_as_recovery(tmp_path, bad):
    model = Script()
    model.bad[1] = bad
    model.fail[1] = ModelLimitError(LimitSignal("minute", retry_at=0), ENTRY, 429)
    saved = []
    s = session(tmp_path, model, replace(ENTRY, context_window=1800), history(4400))
    s._usage_tracker.context_tokens = 1440
    events = _run(s, "next", save_recovery=saved.append)
    assert isinstance(events[-1], TurnFinished)
    assert len(model.summaries) == 1 and not s.checkpoint
    assert len(model.requests) == 2 and model.requests[0] == model.requests[1]
    assert all("Summarize" not in str(p) for p in saved)
    assert s.usage_snapshot.summary_requests == 1


@pytest.mark.parametrize("batches, overflow", [(5, False), (11, False), (4, True)])
def test_rejected_summary_waits_for_growth_or_explicit_overflow(tmp_path, batches, overflow):
    # Around 168k input tokens. Each batch moves the cut but adds only ~1k.
    original = history(4000) * 164
    model = Script(batches)
    model.bad[1] = "invalid JSON with private content"
    if overflow:
        model.fail[4] = context_overflow()
    s = session(tmp_path, model, replace(ENTRY, context_window=200_000), original)
    events = _run(s, "continue")
    assert isinstance(events[-1], TurnFinished)
    progress = [e for e in events if isinstance(e, CompactionProgress)]
    assert "JSON" in progress[1].reason and "private content" not in str(progress)
    assert s.conversation_history[:len(original)] == original
    assert len(s._tools.calls) == len(set(s._tools.calls))
    if batches == 5:
        assert statuses(events) == ["started", "skipped"]
        assert not s.checkpoint and s.usage_snapshot.summary_requests == 1
        assert statuses(manual(s)) == ["started", "completed"]
    else:
        assert statuses(events) == ["started", "skipped", "started", "completed"]
        assert (progress[2].before - progress[0].before < 10_000) == overflow
        assert model.summaries[1]["through"] > model.summaries[0]["through"]
        assert s.checkpoint and s.usage_snapshot.summary_requests == 2


def test_segments_bounded_atomic_cancelled_and_unprofitable(tmp_path):
    original = history(2600) * 12
    model = Script()
    s = session(tmp_path, model, replace(ENTRY, context_window=1600), original)
    model.bad[2] = "bad"
    assert statuses(manual(s)) == ["started", "failed"]
    assert len(model.summaries) == 2 and s.checkpoint is None
    assert statuses(manual(s))[-1] == "failed" and len(model.summaries) == 8
    assert s.usage_snapshot.summary_usage.total_tokens == 960
    assert s.usage_snapshot.session_turns == 0
    small = session(tmp_path, Script(), initial=history(400))
    assert statuses(manual(small)) == ["started", "skipped"]
    assert small.checkpoint is None
    assert statuses(manual(session(tmp_path, Script()))) == ["skipped"]

    async def cancel():
        closed = asyncio.Event()
        ready = asyncio.Event()

        async def wait():
            try:
                ready.set()
                await asyncio.Event().wait()
            finally:
                closed.set()

        model.hook = wait
        task = asyncio.create_task(collect(s.run_turn("abort", "key")))
        await asyncio.wait_for(ready.wait(), 2)
        s.cancel()
        events = await asyncio.wait_for(task, 2)
        assert closed.is_set() and isinstance(events[-1], TurnCancelled)
        assert statuses(events) == ["started", "cancelled"]
        assert s.usage_snapshot.context_tokens is None and s.conversation_history == original
        assert s.usage_snapshot.summary_requests == 9

    asyncio.run(cancel())


def controller(tmp_path, store, entry=UNKNOWN, loaded=None):
    return SessionPersistenceController(
        store=store,
        session_id=SID,
        cwd=str(tmp_path),
        entry=entry,
        thinking=None,
        lock=None,
        persisted=loaded is not None,
        mode="chat",
        loaded=loaded,
    )


def test_migration_checkpoint_restart_atomicity_corruption_and_delete(tmp_path):
    store = SessionStore(tmp_path / "config")
    model = Script()
    s = session(tmp_path, model, initial=history())
    c = controller(tmp_path, store)
    try:
        c.commit_finished_turn(s, user_text="inspect", reply="done", transcript="replay")
        before = store.load_session(SID, include_turns=True)
        with sqlite3.connect(store.db_path) as db:
            db.execute("DROP TABLE session_checkpoints")
            db.execute("UPDATE meta SET value='2' WHERE key='schema_version'")
        assert store.load_session(SID, include_turns=True) == before
        (backup,) = store.base_dir.glob("*.v2-backup-*")
        with sqlite3.connect(backup) as db:
            assert db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone() == (
                "2",
            )
            assert_private(backup, 0o600)
        assert statuses(manual(s, c)) == ["started", "completed"]
        after = SessionStore(store.base_dir).load_session(SID, include_turns=True)
        assert after == replace(before, checkpoint=s.checkpoint)
        assert after.checkpoint.end == 2 and s.usage_snapshot.session_turns == 0
        assert s.usage_snapshot.context_source == "estimated"
        assert s.usage_snapshot.last_request is None
        old = s.checkpoint
        model.reply = "o" * 3000
        _run(s, "more")
        c.commit_finished_turn(s, user_text="more", reply=model.reply)
        _run(s, "latest")
        c.commit_finished_turn(s, user_text="latest", reply=model.reply)
        with sqlite3.connect(store.db_path) as db:
            db.execute(
                "CREATE TRIGGER stop BEFORE INSERT ON session_checkpoints "
                "BEGIN SELECT RAISE(ABORT, 'write refused'); END"
            )
        with pytest.raises(SnowError):
            manual(s, c)
        assert store.load_session(SID).checkpoint == s.checkpoint == old
        assert s.usage_snapshot.summary_requests == 2
        with sqlite3.connect(store.db_path) as db:
            db.execute("DROP TRIGGER stop")
        assert statuses(manual(s, c))[-1] == "completed"
        assert store.load_session(SID).checkpoint.end > old.end
        with sqlite3.connect(store.db_path) as db:
            db.execute("UPDATE session_checkpoints SET digest='wrong'")
        assert store.load_session(SID).checkpoint is None
        with sqlite3.connect(store.db_path) as db:
            db.execute("UPDATE session_checkpoints SET summary_json=x'FF'")
        assert store.load_session(SID).messages == s.conversation_history
    finally:
        c.close()
    store.delete_session(SID)
    with sqlite3.connect(store.db_path) as db:
        assert not db.execute("SELECT * FROM session_checkpoints").fetchall()


def test_pending_resume_rebuilds_from_paired_increment_and_rolls_back_on_disk_error(tmp_path):
    store = SessionStore(tmp_path / "config")
    entry = replace(ENTRY, context_window=2400)
    model = Script(2)
    model.fail[3] = ModelLimitError(LimitSignal("budget"), entry, 429)
    s = session(tmp_path, model, entry)
    c = controller(tmp_path, store, entry)
    try:
        events = asyncio.run(collect(c.run_turn(s, "original", "key")))
        assert statuses(events) == ["started", "completed"]
        assert isinstance(events[-1], TurnFailed)
        loaded = store.load_session(SID)
        assert loaded.checkpoint is None and not loaded.messages
        assert len(loaded.pending.messages) == 7
        assert not s.conversation_history and not s.checkpoint
    finally:
        c.close()
    s = session(tmp_path, model, entry)
    c = controller(tmp_path, store, entry, loaded)
    try:
        events = asyncio.run(collect(c.run_turn(s, "original", "key", resume=True)))
        assert events[-1].reply == "done"
        assert s.checkpoint and not s._tools.calls
        assert s.conversation_history[:-1] == loaded.pending.messages
        before_commit = store.load_session(SID)
        assert before_commit.pending is None and before_commit.checkpoint is None
        assert not before_commit.messages
        assert before_commit.unfinished.request.messages == s.conversation_history
        with sqlite3.connect(store.db_path) as db:
            db.execute(
                "CREATE TRIGGER stop BEFORE INSERT ON session_checkpoints "
                "BEGIN SELECT RAISE(ABORT, 'write refused'); END"
            )
        with pytest.raises(SnowError):
            c.commit_finished_turn(s, user_text="original", reply="done")
        assert store.load_session(SID) == before_commit
        with sqlite3.connect(store.db_path) as db:
            db.execute("DROP TRIGGER stop")
        c.commit_finished_turn(s, user_text="original", reply="done")
        saved = store.load_session(SID, include_turns=True)
        assert saved.pending is None and saved.unfinished is None
        assert saved.checkpoint == s.checkpoint
        assert saved.messages == saved.turns[0].messages == s.conversation_history
    finally:
        c.close()


def test_failed_work_after_summary_restores_history_usage_and_deliveries(tmp_path):
    model = Script()
    s = session(tmp_path, model, replace(ENTRY, context_window=1500), history())
    s._usage_tracker.context_tokens = 1200

    async def inject():
        s.inbox.enqueue("steer", "steer")
        s.background.finish_subagent("bg", "explore", "completed", {}, deliver=True)

    model.hook = inject
    model.fail[1] = SnowError("model_request_failed", "failed")
    events = _run(s, "new")
    assert statuses(events) == ["started", "completed"]
    assert isinstance(events[-1], TurnFailed)
    assert s.conversation_history == history() and not s.checkpoint
    assert s.usage_snapshot.context_tokens == 1200
    assert s.usage_snapshot.session_usage == SUMMARY_USAGE
    assert events[-1].rolled_back_steers[0].text == "steer"
    assert s.background.pending_deliveries()[0].run_id == "bg"


def test_plan_child_and_goal_isolation(tmp_path, snow_config):
    from test_agent_goal import _ACHIEVED

    original = history()
    plan = AgentSession(UNKNOWN, AgentTools(tmp_path), initial_history=original)
    plan._adapter = Script()
    plan.set_mode(PLAN)
    assert statuses(manual(plan))[-1] == "completed"
    _run(plan, "continue")
    messages, schemas = plan.adapter.requests[-1]
    assert PLAN_MODE_DIRECTIVE in messages[0]["content"]
    assert "saved-fact" in str(messages)
    assert not {"Write", "Bash", "Edit"} & {tool["name"] for tool in schemas}
    child = session(tmp_path, Script(), depth=1)
    _run(child, "child")
    assert "saved-fact" not in str(child.adapter.requests)
    worker = session(tmp_path, Script(), replace(ENTRY, context_window=1800), original)
    worker._usage_tracker.context_tokens = 1440
    reviewer = AgentSession(UNKNOWN, ReadOnlyAgentTools(tmp_path))
    reviewer._adapter = Script()
    reviewer.adapter.reply = _ACHIEVED
    machine = make_machine(criteria=GoalCriteria())
    machine.start()
    events = _drive(machine, worker, tmp_path, reviewer=reviewer)
    assert machine.status == "achieved"
    assert worker.checkpoint and not reviewer.checkpoint
    assert [
        e.event.reply
        for e in events
        if isinstance(e, GoalWorkerEvent) and isinstance(e.event, TurnFinished)
    ] == ["done"]
    assert "saved-fact" not in str(reviewer.adapter.requests)


def test_chat_compact_command_and_cancel(tmp_path):
    first, second = make_entries(tmp_path)
    model = Script()
    s = session(tmp_path, model, first, history())
    app = make_app(tmp_path, {first.id: s}, first, second)

    async def scenario():
        ready = asyncio.Event()

        async def wait():
            ready.set()
            await asyncio.Event().wait()

        model.hook = wait
        async with app.run_test(size=(110, 32)) as pilot:
            app.execute_command("/compact extra")
            assert "Usage: /compact" in app.transcript_text
            app.execute_command("/compact")
            await wait_until(ready.is_set, pilot)
            app.execute_command("/compact")
            app.execute_command("/new")
            assert "active turn" in app.transcript_text
            assert not s.inbox.has_pending
            await pilot.press("ctrl+c")
            await wait_until(lambda: not app.turn_running, pilot)
            assert "compaction cancelled" in app.transcript_text
            assert s.checkpoint is None
            model.hook = None
            app.execute_command("/compact")
            await wait_until(lambda: not app.turn_running, pilot)
            app.execute_command("/usage")
            assert "compaction completed" in app.transcript_text
            assert "Summaries" in app.transcript_text and "saved-fact" not in app.transcript_text
            assert s.usage_snapshot.session_turns == 0 and s.checkpoint

    asyncio.run(scenario())


def test_agent_run_json_resumes_checkpoint(tmp_path, snow_config, capsys, monkeypatch):
    model = Script()
    first, second = make_entries(tmp_path)
    from _agent_tui_harness import isolated_models_path

    config = isolated_models_path(tmp_path, first, second)
    s = session(tmp_path, model, first, history())
    c = controller(tmp_path, SessionStore(snow_config), first)
    try:
        c.commit_finished_turn(s, user_text="inspect", reply="done")
        manual(s, c)
    finally:
        c.close()
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_: model)
    for resume in (["--continue"], ["--session", SID]):
        assert (
            run_cli(
                [
                    "agent",
                    "run",
                    "--config",
                    str(config),
                    "--cwd",
                    str(tmp_path),
                    *resume,
                    "next",
                    "--json",
                ]
            )
            == 0
        )
        result = json.loads(capsys.readouterr().out)
        assert result["reply"] == "done" and result["usage"]["summary"]["requests"] == 0
        assert "saved-fact" in str(model.requests[-1])
        assert "e" * 3200 not in str(model.requests[-1])


def response_bytes(protocol, text):
    if protocol == "responses":
        return _sse(
            {"type": "response.output_text.delta", "delta": text},
            {"type": "response.completed", "response": {"status": "completed"}},
        )
    if protocol == "messages":
        from test_agent_usage import _sse as event

        return b"".join(
            event(e)
            for e in [
                {"type": "message_start", "message": {"role": "assistant"}},
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": text},
                },
                {"type": "content_block_stop", "index": 0},
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn"},
                    "usage": {"output_tokens": 10},
                },
                {"type": "message_stop"},
            ]
        )
    return _sse(_chat_chunk({"content": text}), _chat_chunk({}, "stop")) + b"data: [DONE]\n\n"


@pytest.mark.parametrize(
    "adapter,protocol",
    [
        (OpenAIModelAdapter, "chat"),
        (OpenAIResponsesModelAdapter, "responses"),
        (AnthropicModelAdapter, "messages"),
    ],
)
def test_protocol_oversize_no_tool_summary_and_work_retry(tmp_path, monkeypatch, adapter, protocol):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    requests = []

    class Handler(_QuietHandler):
        def do_POST(self):
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            if len(requests) == 1:
                error = (
                    {"code": "context_length_exceeded"}
                    if protocol != "messages"
                    else {
                        "type": "invalid_request_error",
                        "message": "prompt is too long: 1001 tokens",
                    }
                )
                self.reply(400, "application/json", json.dumps({"error": error}).encode())
            else:
                text = summary(2) if len(requests) == 2 else "done"
                self.reply(200, "text/event-stream", response_bytes(protocol, text))

    with _loopback(Handler) as url:
        entry = replace(
            UNKNOWN,
            base_url=url + "/v1",
            protocol="anthropic" if protocol == "messages" else "openai",
        )
        original = (USER, answer("z" * 3200), _batch("latest"), _result("latest"))
        s = session(tmp_path, adapter(entry), entry, original, primer="private primer")
        events = _run(s, "next")
    assert isinstance(events[-1], TurnFinished) and events[-1].reply == "done"
    first, fold, final = requests
    assert "tools" not in fold and "private primer" not in str(fold)
    assert "tools" in first and "tools" in final
    assert "saved-fact" in str(final) and "z" * 3200 not in str(final)
    assert "latest" in str(final) and "latest" not in str(fold)


@pytest.mark.parametrize("status", [400, 422])
def test_non_context_client_error_does_not_retry(tmp_path, status):
    from test_model_stream_transport import _model_endpoint

    with _model_endpoint(status) as (url, requests):
        entry = replace(UNKNOWN, base_url=url)
        s = session(tmp_path, OpenAIModelAdapter(entry), entry, history())
        events = _run(s, "next")
    assert events[-1].code == "model_request_failed" and len(requests) == 1
    assert not statuses(events)


def test_private_config_omitted_and_segment_merge_preserves_earlier_fields(tmp_path):
    model = Script()
    call = ToolCallPart("config", "Read", {"file_path": "/dir/models.yaml"}, "{}")
    original = (
        USER,
        NeutralMessage("assistant", (call,)),
        _result("config", "private-value" * 400),
        *history(2600),
        *history(2600),
        *history(2600),
    )
    s = session(tmp_path, model, replace(ENTRY, context_window=1600), original)
    assert statuses(manual(s))[-1] == "completed"
    assert 1 < len(model.summaries) <= 6
    assert "private-value" not in str(model.summaries)
    assert "saved-fact-1" in s.checkpoint.text
    assert s.checkpoint.end == model.summaries[-1]["through"]
    assert s.conversation_history == original


@pytest.mark.parametrize("fail", [True, False])
def test_agent_run_json_auto_summary_cost_and_failure(
    tmp_path, snow_config, capsys, monkeypatch, fail
):
    from _agent_tui_harness import isolated_models_path

    model = Script()
    first, second = make_entries(tmp_path)
    config = isolated_models_path(tmp_path, first, second)
    model.fail[1] = context_overflow()
    if fail:
        model.fail[2] = context_overflow()
    store = SessionStore(snow_config)
    c = controller(tmp_path, store, first)
    try:
        s = session(tmp_path, model, first, history())
        c.commit_finished_turn(s, user_text="inspect", reply="done")
    finally:
        c.close()
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_: model)
    code = run_cli(
        ["agent", "run", "--config", str(config), "--session", SID, "next", "--json"]
    )
    output = capsys.readouterr()
    payload = json.loads(output.out)
    assert code == int(fail) and "compaction completed" in output.err
    assert "saved-fact" not in str(output)
    usage = (payload["error"]["details"] if fail else payload)["usage"]
    assert usage["summary"]["total_tokens"] == 120
    assert usage["requests"] == (1 if fail else 2)
    assert usage["total_tokens"] == (120 if fail else 170)
    assert (store.load_session(SID).checkpoint is None) == fail


def test_manual_compact_ignores_unfinished_turn_and_keeps_recovery(tmp_path):
    store = SessionStore(tmp_path / "config")
    model = Script(1)
    model.fail[1] = SnowError("model_request_failed", "interrupted")
    entry = replace(ENTRY, context_window=2400)
    committed = history()
    c = controller(tmp_path, store, entry)
    try:
        s = session(tmp_path, model, entry, committed)
        c.commit_finished_turn(s, user_text="inspect", reply="done")
        events = asyncio.run(collect(c.run_turn(s, "unfinished-secret-prompt", "key")))
        assert isinstance(events[-1], TurnFailed)
        assert s.conversation_history == committed
        assert statuses(manual(s, c))[-1] == "completed"
        loaded = store.load_session(SID)
        assert loaded.checkpoint is not None
        assert loaded.checkpoint.end <= len(committed)
        assert "unfinished-secret-prompt" not in str(model.summaries)
        assert loaded.unfinished is not None
        assert loaded.unfinished.request.user_text == "unfinished-secret-prompt"
        model.fail.clear()
        resumed = asyncio.run(
            collect(c.run_turn(s, "unfinished-secret-prompt", "key", resume=True))
        )
        assert isinstance(resumed[-1], TurnFinished)
        c.commit_finished_turn(s, user_text="unfinished-secret-prompt", reply=resumed[-1].reply)
        final = store.load_session(SID)
        assert final.turn_count == 2 and final.unfinished is None
    finally:
        c.close()
