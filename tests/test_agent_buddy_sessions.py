"""Persisted Buddy history and independent chat snapshots over the real Agent loop."""

import asyncio
from dataclasses import replace

from _platform_checks import assert_private
from snow_agent.core import agent_loop
from snow_agent.core.agent_buddies import default_buddy
from snow_agent.core.agent_runtime import INTERACTIVE_CAPABILITIES, AgentRuntime, RuntimeSpec
from snow_agent.core.agent_session_schema import SESSION_SCHEMA_VERSION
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
            assert spec.store.get_session_meta(runtime.session_id).title == "first question"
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
            conn.execute("DROP TABLE buddy_messages")
            conn.execute("DROP TABLE buddy_turns")
            conn.execute("DROP TABLE buddy_threads")
            conn.execute("DROP TABLE session_forks")
            conn.execute("UPDATE meta SET value='3' WHERE key='schema_version'")
        rt = AgentRuntime.open(replace(spec, session_id=sid))
        try:
            await _ask(rt, default_buddy(), "new-question")
            (backup,) = store.db_path.parent.glob("*.v3-backup-*")
            assert_private(backup, 0o600)
            with sqlite3.connect(backup) as conn:
                assert conn.execute("SELECT turn_count FROM sessions").fetchone() == (1,)
            preview = rt.preview_buddy(rt.list_buddy_sessions()[0]["session_id"])
            assert preview.turns[0].messages[-1].display_text() == "old-1"
            assert preview.turns[1].buddy.reply == "new-2"
        finally:
            await rt.close()

    asyncio.run(scenario())


def test_buddy_jsonl_index_tail_repair_corruption_and_delete(tmp_path, monkeypatch):
    import sqlite3

    import pytest

    from snow_agent.core.agent_buddy_store import read_buddy_turns
    from snow_agent.core.agent_session_codec import serialize_message
    from snow_agent.core.errors import SnowError

    (tmp_path / "detail.txt").write_text("buddy-tool-evidence-9182")
    spec, fake = _runtime_fixture(
        tmp_path,
        monkeypatch,
        [
            _reply("main-answer-1"),
            _tool_call("b1", "Read", {"file_path": "detail.txt"}),
            _reply("buddy-answer-1"),
            _reply("buddy-answer-2"),
            _reply("fork-answer-3"),
        ],
    )
    store = spec.store

    async def scenario():
        rt = AgentRuntime.open(spec)
        mentor = default_buddy()
        try:
            await _chat(rt, "main-question-1")
            await _ask(rt, mentor, "check detail")
            parent = rt.session_id
            (thread,) = rt.list_buddy_sessions()
            buddy_id = thread["session_id"]
            buddy_path = store.base_dir / "sessions" / f"{buddy_id}.jsonl"
            assert buddy_path.is_file()
            assert_private(buddy_path, 0o600)
            assert_private(buddy_path.parent, 0o700)

            turns = read_buddy_turns(store, parent, "mentor")
            assert len(turns) == 1 and len(turns[0].messages) == 4
            expected_lines = [(serialize_message(m) + "\n").encode() for m in turns[0].messages]
            assert buddy_path.read_bytes().splitlines(keepends=True) == expected_lines

            with sqlite3.connect(store.db_path) as db:
                turn_cols = {r[1] for r in db.execute("PRAGMA table_info(buddy_turns)")}
                assert "messages_json" not in turn_cols
                msg_rows = db.execute(
                    "SELECT byte_offset, byte_length FROM buddy_messages"
                    " WHERE buddy_id=? ORDER BY msg_index",
                    (buddy_id,),
                ).fetchall()
                assert [buddy_path.read_bytes()[p:p + n] for p, n in msg_rows] == expected_lines
                assert db.execute(
                    "SELECT message_count FROM buddy_threads WHERE buddy_id=?", (buddy_id,),
                ).fetchone() == (4,)

            # Simulate a crashed append leaving an unindexed tail in Buddy's JSONL.
            with buddy_path.open("ab") as out:
                out.write(b'{"unfinished":')
            assert read_buddy_turns(store, parent, "mentor") == turns

            # The next Buddy turn truncates the unindexed tail and appends cleanly.
            await _ask(rt, mentor, "second question")
            assert len(buddy_path.read_bytes().splitlines()) == 6

            # Fork carries both main context and Buddy's private tool results from JSONL.
            preview = rt.preview_buddy(buddy_id)
            fork = rt.fork_buddy(preview)
            fork_path = store.base_dir / "sessions" / f"{fork}.jsonl"
            assert fork_path.is_file()
            await rt.switch_to_resumed(fork)
            await _chat(rt, "continue in fork")
            history = _history(fake)
            assert "buddy-tool-evidence-9182" in history
            assert "main-answer-1" in history
            assert "buddy-answer-2" in history

            # Tampering with Buddy JSONL breaks Buddy reads/forks, not main session replay.
            with buddy_path.open("r+b") as out:
                out.write(b"!")
            loaded_parent = store.load_session(parent, include_turns=True)
            assert [t.buddy.reply for t in loaded_parent.turns if t.buddy] == [
                "buddy-answer-1", "buddy-answer-2",
            ]
            with pytest.raises(SnowError) as err:
                read_buddy_turns(store, parent, "mentor")
            assert err.value.code == "session_corrupt"
            with pytest.raises(SnowError) as err:
                rt.fork_buddy(preview)
            assert err.value.code == "session_corrupt"
        finally:
            await rt.close()

        # Deleting the parent removes both main and Buddy JSONLs, keeping the fork intact.
        store.delete_session(parent)
        assert not (store.base_dir / "sessions" / f"{parent}.jsonl").exists()
        assert not buddy_path.exists()
        assert fork_path.is_file()
        fork_loaded = store.load_session(fork, include_turns=True)
        assert fork_loaded.turns[-1].messages[-1].display_text() == "fork-answer-3"

    asyncio.run(scenario())


def test_v5_buddy_payload_migration_rolls_back_and_retries(tmp_path, monkeypatch):
    import json
    import sqlite3

    import pytest

    from snow_agent.core.agent_session_codec import new_buddy_id, serialize_message
    from snow_agent.core.errors import SnowError
    from snow_agent.core.model_messages import (
        NeutralMessage,
        TextPart,
        ToolCallPart,
        ToolResultPart,
        neutral_user_message,
    )

    spec, fake = _runtime_fixture(
        tmp_path, monkeypatch, [_reply("main-1"), _reply("buddy-after-mig")],
    )
    store = spec.store

    async def scenario():
        rt = AgentRuntime.open(spec)
        try:
            await _chat(rt, "main-q-1")
            parent = rt.session_id
        finally:
            await rt.close()

        buddy_id = new_buddy_id()
        turn_msgs = (
            neutral_user_message("旧问题 · Unicode"),
            NeutralMessage(
                "assistant", (ToolCallPart("c1", "Read", {"file_path": "a.txt"}, "{}"),),
            ),
            NeutralMessage("tool", (ToolResultPart("c1", "Read", '{"ok":true}'),)),
            NeutralMessage("assistant", (TextPart("旧答复 · 完整结论"),)),
        )
        raw_list = [serialize_message(m) for m in turn_msgs]
        bad_raw = raw_list[:]
        bad_doc = json.loads(bad_raw[0])
        bad_doc["v"] = 999
        bad_raw[0] = json.dumps(bad_doc)

        # Downgrade the DB to Schema v5 with legacy buddy_turns.messages_json.
        with sqlite3.connect(store.db_path) as db:
            db.execute("DROP TABLE buddy_messages")
            db.execute("DROP TABLE buddy_turns")
            db.execute("DROP TABLE buddy_threads")
            db.execute(
                "CREATE TABLE buddy_threads ("
                " buddy_id TEXT PRIMARY KEY,"
                " session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,"
                " name TEXT NOT NULL, name_key TEXT NOT NULL, UNIQUE(session_id, name_key))"
            )
            db.execute(
                "CREATE TABLE buddy_turns ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " buddy_id TEXT NOT NULL REFERENCES buddy_threads(buddy_id) ON DELETE CASCADE,"
                " main_count INTEGER NOT NULL, after_turn INTEGER NOT NULL,"
                " inline_position INTEGER NOT NULL DEFAULT 0, model_id TEXT NOT NULL,"
                " thinking_json TEXT, question TEXT, reply TEXT NOT NULL,"
                " messages_json TEXT NOT NULL, created_at TEXT NOT NULL)"
            )
            db.execute("CREATE INDEX idx_buddy_turns_thread ON buddy_turns(buddy_id, id)")
            db.execute(
                "INSERT INTO buddy_threads VALUES (?, ?, 'mentor', 'mentor')", (buddy_id, parent),
            )
            db.execute(
                "INSERT INTO buddy_turns(id, buddy_id, main_count, after_turn, inline_position,"
                " model_id, thinking_json, question, reply, messages_json, created_at)"
                " VALUES (7, ?, 2, 1, 0, 'm1', NULL, '旧问题 · Unicode', '旧答复 · 完整结论',"
                " ?, 'now')",
                (buddy_id, json.dumps(bad_raw, ensure_ascii=False)),
            )
            db.execute("UPDATE meta SET value='5' WHERE key='schema_version'")

        buddy_path = store.base_dir / "sessions" / f"{buddy_id}.jsonl"
        with pytest.raises(SnowError) as err:
            store.init()
        assert err.value.code == "session_store_version_too_new"
        assert not buddy_path.exists()
        with sqlite3.connect(store.db_path) as db:
            ver = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            assert ver == ("5",)
            db.execute(
                "UPDATE buddy_turns SET messages_json=? WHERE id=7",
                (json.dumps(raw_list, ensure_ascii=False),),
            )

        # Unrelated pre-existing file is refused without overwriting it.
        buddy_path.write_bytes(b"unrelated")
        with pytest.raises(SnowError, match="JSONL"):
            store.init()
        assert buddy_path.read_bytes() == b"unrelated"

        # Crash prefix partway through a multi-byte UTF-8 line resumes cleanly.
        buddy_path.write_bytes(raw_list[0].encode("utf-8")[:-5])
        rt = AgentRuntime.open(replace(spec, session_id=parent))
        try:
            assert any(store.base_dir.glob("*.v5-backup-*"))
            assert [t.buddy.reply for t in rt.info.turns if t.buddy] == ["旧答复 · 完整结论"]
            assert buddy_path.is_file()
            with sqlite3.connect(store.db_path) as db:
                ver = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
                assert ver == (str(SESSION_SCHEMA_VERSION),)
                assert not db.execute(
                    "SELECT name FROM sqlite_master WHERE name='legacy_buddy_turns'"
                ).fetchall()
                assert db.execute(
                    "SELECT name FROM sqlite_master"
                    " WHERE type='index' AND name='idx_buddy_turns_thread'"
                ).fetchone()
                assert db.execute(
                    "SELECT message_count FROM buddy_threads WHERE buddy_id=?", (buddy_id,),
                ).fetchone() == (4,)

            # Continuing the migrated Buddy retains both main context and migrated Buddy turns.
            await _ask(rt, default_buddy(), "follow-up after migration")
            history = _history(fake)
            assert "main-1" in history
            assert "旧问题 · Unicode" in history and "旧答复 · 完整结论" in history
            preview = rt.preview_buddy(buddy_id)
            fork = rt.fork_buddy(preview)
            assert len(store.load_session(fork).messages) > 4
        finally:
            await rt.close()

    asyncio.run(scenario())
