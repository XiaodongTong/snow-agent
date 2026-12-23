"""Persisted Buddy history and independent chat snapshots over the real Agent loop."""

import asyncio
from dataclasses import replace

from snow_agent.core import agent_loop
from snow_agent.core.agent_buddies import default_buddy
from snow_agent.core.agent_runtime import INTERACTIVE_CAPABILITIES, AgentRuntime, RuntimeSpec
from snow_agent.core.agent_session_store import SessionStore
from test_agent_runtime import _reply, _ScriptedAdapter, _tool_call, _write_models_yaml


def _runtime_fixture(tmp_path, monkeypatch, steps):
    config, _ = _write_models_yaml(tmp_path)
    fake = _ScriptedAdapter(steps)
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: fake)
    store = SessionStore(tmp_path / "store")
    spec = RuntimeSpec(
        capabilities=INTERACTIVE_CAPABILITIES,
        config_path=config,
        cwd=tmp_path,
        store=store,
    )
    return spec, fake


async def _chat(runtime, text):
    runtime.submit(text)
    outcome = await runtime.wait_for_completion()
    assert outcome.ok, outcome.error


async def _ask(runtime, buddy, question):
    outcome = await runtime.ask_buddy(buddy, question, lambda event: None)
    assert outcome.ok, outcome.error


def _history(fake):
    return "\n".join(message["content"] or "" for message in fake.requests[-1]["history"])


def test_buddy_history_across_silent_turns_and_roles(tmp_path, monkeypatch):
    (tmp_path / "observations.txt").write_text("evidence-7315")
    spec, fake = _runtime_fixture(
        tmp_path,
        monkeypatch,
        [
            _tool_call("first", "Read", {"file_path": "observations.txt"}),
            _reply("reconsidered-421"),
            _reply("revised-883"),
            _reply("insight-372"),
            _reply("other-413"),
            _reply("changed-322"),
            _reply("insight-984"),
        ],
    )

    async def scenario():
        runtime = AgentRuntime.open(spec)
        mentor = default_buddy()
        try:
            await _chat(runtime, "investigate-731")
            await _chat(runtime, "correction-892")
            await _ask(runtime, mentor, "why-827")
            history = _history(fake)
            assert "evidence-7315" not in history and "reconsidered-421" in history
            await _ask(runtime, replace(mentor, name="peer"), "check-943")
            assert "evidence-7315" not in _history(fake) and "insight-372" not in _history(fake)
            await _chat(runtime, "proceed-883")
            assert "insight-372" not in _history(fake) and "other-413" not in _history(fake)
            await _ask(runtime, mentor, "explain-514")
            history = _history(fake)
            assert "other-413" not in history
            assert "evidence-7315" not in history
            expected = [
                "investigate-731",
                "reconsidered-421",
                "correction-892",
                "revised-883",
                "why-827",
                "insight-372",
                "proceed-883",
                "changed-322",
                "explain-514",
            ]
            assert all(history.count(token) == 1 for token in expected)
            assert sorted(expected, key=history.index) == expected
        finally:
            await runtime.close()

    asyncio.run(scenario())


def test_buddy_can_request_tool_results_from_committed_main_chat(tmp_path, monkeypatch):
    (tmp_path / "proof.txt").write_text("verification-7241")
    requested = []

    def read_proof(history, tools):
        prompt = "\n".join(m["content"] or "" for m in history)
        assert requested[-1] in prompt
        assert "verification-7241" not in prompt and prompt.count("original-request") == 1
        assert "line 4" in prompt and "conclusion-751" in prompt
        read = next(t for t in tools if t["name"] == "Read")
        assert "message_line" in read["parameters"]["properties"]
        return _tool_call("lookup", "Read", {"file_path": requested[-1], "message_line": 3})

    spec, fake = _runtime_fixture(tmp_path, monkeypatch, [
        _tool_call("proof", "Read", {"file_path": "proof.txt"}), _reply("conclusion-751"),
        read_proof, _reply("verified"), _reply("restricted"),
    ])

    async def scenario():
        runtime = AgentRuntime.open(spec)
        try:
            await _chat(runtime, "original-request")
            requested.append(str(spec.store.base_dir / "sessions" / f"{runtime.session_id}.jsonl"))
            assert not any("message_line" in str(m) for m in fake.requests[-1]["history"])
            mentor = default_buddy()
            await _ask(runtime, mentor, "please verify")
            assert "verification-7241" in _history(fake)
            assert _history(fake).count("original-request") == 1
            await _ask(runtime, replace(mentor, name="restricted", tools=("Glob",)), "check")
            assert requested[-1] not in _history(fake) and "verification-7241" not in _history(fake)
            assert "Read" not in fake.requests[-1]["tool_names"]
        finally:
            await runtime.close()

    asyncio.run(scenario())


def test_buddy_persists_replays_and_forks_an_independent_snapshot(tmp_path, monkeypatch):
    (tmp_path / "notes.txt").write_text("evidence-4721")
    spec, fake = _runtime_fixture(
        tmp_path,
        monkeypatch,
        [
            _tool_call("first", "Read", {"file_path": "notes.txt"}),
            _reply("reason-1"),
            _reply("comment-2"),
            _reply("private-peer"),
            _reply("later-3"),
            _reply("answer-4"),
            _reply("after-preview-5"),
            _reply("fork-only-6"),
            _reply("main-only-7"),
            _reply("continued-8"),
        ],
    )
    store = spec.store
    mentor = replace(default_buddy(), model="m2")

    async def scenario():
        runtime = AgentRuntime.open(spec)
        parent = runtime.session_id
        try:
            await _chat(runtime, "original-1")
            outcome = await runtime.ask_buddy(
                mentor, "decision excerpt", lambda _: None, automatic=True
            )
            assert outcome.ok
            assert _history(fake).count("original-1") == 1
            assert "evidence-4721" not in _history(fake)
            await _ask(runtime, replace(mentor, name="peer"), "peer-question")
            await _chat(runtime, "update-3")
            assert store.latest_session_for_cwd(str(tmp_path)).session_id == parent
        finally:
            await runtime.close()

        runtime = AgentRuntime.open(replace(spec, session_id=parent))
        try:
            replies = [t.buddy.reply for t in runtime.info.turns if t.buddy]
            assert replies == ["comment-2", "private-peer"]
            assert runtime.info.total_turns == 2
            await _ask(runtime, mentor, "follow-up-4")
            history = _history(fake)
            assert "evidence-4721" not in history and history.count("original-1") == 1
            for text in ("reason-1", "comment-2", "later-3", "follow-up-4"):
                assert history.count(text) == 1
            assert "private-peer" not in history and "decision excerpt" not in history
            sessions = runtime.list_buddy_sessions()
            assert len(sessions) == 2
            thread = next(x for x in sessions if x["name"] == "mentor")
            assert thread["parent_id"] == parent and thread["turn_count"] == 2
            preview = runtime.preview_buddy(thread["session_id"])
            assert [t.buddy.name if t.buddy else "main" for t in preview.turns] == [
                "main",
                "mentor",
                "main",
                "mentor",
            ]
            assert preview.turns[1].buddy.question is None
            assert preview.turns[-1].buddy.question == "follow-up-4"
            assert len(store.list_sessions()["sessions"]) == 1
            await _chat(runtime, "more progress")
            assert "answer-4" not in _history(fake)
            fork = runtime.fork_buddy(preview)
            duplicate = runtime.fork_buddy(preview)
            assert len({parent, fork, duplicate}) == 3
            assert store.model_favorites(spec.config_path, {"m1", "m2"}).frequent == ("m1",)
            await runtime.switch_to_resumed(fork)
            assert runtime.entry.id == "m2"
            await _chat(runtime, "explore-6")
            assert "Write" in fake.requests[-1]["tool_names"]
            history = _history(fake)
            for text in ("evidence-4721", "reason-1", "comment-2", "later-3", "answer-4"):
                assert history.count(text) == 1
            for text in ("automatic follow-up:", "after-preview-5", "private-peer"):
                assert text not in history
            await runtime.switch_to_resumed(parent)
            assert runtime.entry.id == "m1"
            await _chat(runtime, "continue-7")
            assert "fork-only-6" not in _history(fake) and "answer-4" not in _history(fake)
            await _ask(runtime, mentor, "continue-8")
            assert "main-only-7" in _history(fake) and "after-preview-5" in _history(fake)
            assert "answer-4" in _history(fake) and "fork-only-6" not in _history(fake)
            await runtime.switch_to_resumed(duplicate)
            store.delete_session(parent)
            assert runtime.list_buddy_sessions() == []
            loaded = store.load_session(fork, include_turns=True)
            assert loaded.turns[-1].messages[-1].display_text() == "fork-only-6"
            assert loaded.turns[1].buddy.reply == "comment-2"
            assert store.get_session_meta(duplicate).turn_count == 4
        finally:
            await runtime.close()

    asyncio.run(scenario())


def test_ask_before_first_main_turn_and_rollback_of_partial_fork(tmp_path, monkeypatch):
    import sqlite3

    import pytest

    from snow_agent.core.errors import SnowError

    spec, _ = _runtime_fixture(tmp_path, monkeypatch, [_reply("first standalone answer")])

    async def scenario():
        runtime = AgentRuntime.open(spec)
        try:
            await _ask(runtime, default_buddy(), "first question")
            (thread,) = runtime.list_buddy_sessions()
            preview = runtime.preview_buddy(thread["session_id"])
            assert len(preview.turns) == 1
            assert preview.turns[0].buddy.reply == "first standalone answer"
            runtime._state.binding.persistence.save_pending(None)
            assert runtime.list_buddy_sessions() == [thread]
            with sqlite3.connect(spec.store.db_path) as conn:
                conn.execute(
                    "CREATE TRIGGER fail BEFORE INSERT ON session_forks "
                    "BEGIN SELECT RAISE(ABORT, 'cannot fork'); END"
                )
            with pytest.raises(SnowError, match="Could not save"):
                runtime.fork_buddy(preview)
            assert len(spec.store.list_sessions()["sessions"]) == 1
            assert spec.store.load_session(runtime.session_id).messages == ()
        finally:
            await runtime.close()

    asyncio.run(scenario())


def test_buddy_answer_while_main_is_running_replays_after_question(tmp_path, monkeypatch):
    from snow_agent.entrypoints.agent_tui.history_replay import build_history_blocks
    from snow_agent.entrypoints.agent_tui.transcript import TranscriptWriter

    ready = asyncio.Event()
    release = asyncio.Event()

    async def slow_main(history, tools):
        ready.set()
        await release.wait()
        return _reply("final-main-answer")

    spec, fake = _runtime_fixture(
        tmp_path, monkeypatch, [slow_main, _reply("early-mentor-answer"), _reply("follow-up")],
    )

    async def scenario():
        runtime = AgentRuntime.open(spec)
        try:
            runtime.submit("waiting-main-question")
            await asyncio.wait_for(ready.wait(), 5)
            await _ask(runtime, default_buddy(), "while-waiting")
            assert _history(fake).count("waiting-main-question") == 1
            release.set()
            assert (await runtime.wait_for_completion()).ok
            await _ask(runtime, default_buddy(), "after completion")
            assert _history(fake).count("waiting-main-question") == 1
            assert _history(fake).count("final-main-answer") == 1
            assert _history(fake).count("early-mentor-answer") == 1
            (thread,) = runtime.list_buddy_sessions()
            preview = runtime.preview_buddy(thread["session_id"])
            fork = runtime.fork_buddy(preview)
            for sid in (fork, runtime.session_id):
                record = spec.store.load_session(sid, include_turns=True)
                output = []
                writer = TranscriptWriter(output.append, width=90)
                writer.replay_session(
                    sid,
                    record.turns,
                    total_turns=record.turn_count,
                    model_id=record.model_id,
                )
                blocks = build_history_blocks(record.turns, width=90)
                for body in ("".join(output), "".join(block.commit(90) for block in blocks)):
                    assert body.count("early-mentor-answer") == 1
                    assert body.index("waiting-main-question") < body.index("early-mentor-answer")
                    assert body.index("early-mentor-answer") < body.index("final-main-answer")
        finally:
            release.set()
            await runtime.close()

    asyncio.run(scenario())


def test_migrate_existing_chat_to_buddy_schema_with_backup(tmp_path, monkeypatch):
    import sqlite3

    spec, _ = _runtime_fixture(tmp_path, monkeypatch, [_reply("old-1"), _reply("new-2")])
    store = spec.store

    async def scenario():
        rt = AgentRuntime.open(spec)
        try:
            await _chat(rt, "existing-task")
            sid = rt.session_id
        finally:
            await rt.close()
        with sqlite3.connect(store.db_path) as conn:
            conn.execute("DROP TABLE buddy_turns")
            conn.execute("DROP TABLE buddy_threads")
            conn.execute("DROP TABLE session_forks")
            conn.execute("UPDATE meta SET value='3' WHERE key='schema_version'")
        rt = AgentRuntime.open(replace(spec, session_id=sid))
        try:
            await _ask(rt, default_buddy(), "new-question")
            (backup,) = store.db_path.parent.glob("*.v3-backup-*")
            assert backup.stat().st_mode & 0o777 == 0o600
            with sqlite3.connect(backup) as conn:
                assert conn.execute("SELECT turn_count FROM sessions").fetchone() == (1,)
            preview = rt.preview_buddy(rt.list_buddy_sessions()[0]["session_id"])
            assert preview.turns[0].messages[-1].display_text() == "old-1"
            assert preview.turns[1].buddy.reply == "new-2"
        finally:
            await rt.close()

    asyncio.run(scenario())
