"""Unit tests for the built-in agent session codec, store and locks.

Covers the lossless NeutralPart / ThinkingChoice round trips (including the
adapter wire-encoding equality after a restore), corruption and
version-guard behaviour, atomic turn commits and recovery boundaries,
the exclusive cross-process flock semantics (holder metadata,
SIGKILL recovery, delete safety), strict task/session object isolation and
keyset pagination stability.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import textwrap
from dataclasses import replace
from pathlib import Path

import pytest

from _platform_checks import assert_private
from snow_agent.core.agent_models import ModelEntry, ThinkingChoice
from snow_agent.core.agent_recovery import PendingRequest, Recovery
from snow_agent.core.agent_session_codec import (
    MAX_PREVIEW_CHARS,
    MAX_SUMMARY_CHARS,
    PAYLOAD_VERSION,
    count_tool_calls,
    derive_session_summary,
    derive_session_title,
    derive_turn_preview,
    deserialize_message,
    deserialize_thinking,
    message_to_public_dict,
    new_session_id,
    serialize_message,
    serialize_thinking,
    validate_session_id,
)
from snow_agent.core.agent_session_schema import (
    SESSION_SCHEMA_VERSION,
    initialize_session_schema,
    read_schema_version,
)
from snow_agent.core.agent_session_store import (
    DB_FILENAME,
    LOCK_DIRNAME,
    SessionLock,
    SessionStore,
    is_session_locked,
)
from snow_agent.core.agent_tools import FileChange
from snow_agent.core.agent_unfinished import UnfinishedTurn
from snow_agent.core.errors import SnowError
from snow_agent.core.model_messages import (
    NeutralMessage,
    OpaqueReasoningPart,
    RedactedThinkingPart,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolResultPart,
)


@pytest.fixture
def config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(tmp_path / "config"))
    return tmp_path / "config"


def _entry(protocol: str) -> ModelEntry:
    key = Path(os.environ["SNOW_AGENT_CONFIG_DIR"]) / "k.env"
    key.parent.mkdir(parents=True, exist_ok=True)
    key.write_text("test-key\n", encoding="utf-8")
    return ModelEntry(
        id=f"prov/{protocol}-model",
        provider="prov",
        protocol=protocol,
        base_url="https://api.example.com/v1",
        model=f"{protocol}-model",
        api_key_path=key,
    )


def _pair(user: str, reply: str) -> list[NeutralMessage]:
    return [
        NeutralMessage("user", (TextPart(text=user),)),
        NeutralMessage("assistant", (TextPart(text=reply),)),
    ]


def _rich_history() -> list[NeutralMessage]:
    """One turn exercising every part kind, including invalid tool JSON."""
    return [
        NeutralMessage("user", (TextPart(text="重构登录重试逻辑\n第二行"),)),
        NeutralMessage(
            "assistant",
            (
                ThinkingPart(
                    thinking="step-by-step reasoning\nwith newlines",
                    signature="EqOBCkYICxgCKkA-sig",
                ),
                RedactedThinkingPart(data="Ep0BCk-encrypted"),
                OpaqueReasoningPart(
                    data={"type": "custom_reasoning", "payload": {"deep": [1, 2]}},
                    protocol="anthropic",
                ),
                TextPart(text="Let me inspect that file."),
                ToolCallPart(
                    call_id="toolu_01ABC",
                    name="Read",
                    arguments={"path": "README.md"},
                    raw_args='{"path": "README.md"}',
                ),
                ToolCallPart(
                    call_id="toolu_02BAD",
                    name="Write",
                    arguments=None,
                    raw_args='{"path": "a.md", content:',
                ),
            ),
        ),
        NeutralMessage(
            "tool",
            (ToolResultPart(call_id="toolu_01ABC", name="Read", content='{"ok": true}'),),
        ),
        NeutralMessage(
            "tool",
            (ToolResultPart(call_id="toolu_02BAD", name="Write", content='{"ok": false}'),),
        ),
        NeutralMessage("assistant", (TextPart(text="最终回答 ✓ preserved"),)),
    ]


# ---- codec: lossless round trips ---------------------------------------------------


def test_message_round_trip_is_lossless_for_every_part() -> None:
    for msg in _rich_history():
        raw = serialize_message(msg)
        doc = json.loads(raw)
        assert doc["v"] == PAYLOAD_VERSION
        assert deserialize_message(raw) == msg
        assert "request_metrics" not in message_to_public_dict(deserialize_message(raw))


def test_optional_metrics_accept_only_numbers_and_leave_checkpoint_digest_stable():
    from snow_agent.core.agent_summary import Checkpoint

    original = NeutralMessage("assistant", (TextPart("answer"),))
    row = json.loads(serialize_message(original))
    row["request_metrics"] = {
        "request_no": 1, "model_ms": 42, "tool_batch_ms": 0, "tool_call_count": 0,
        "tool_error_count": 0, "estimated_input_tokens": 120, "unknown": "private",
    }
    loaded = deserialize_message(json.dumps(row))
    assert loaded.request_metrics.first_event_ms is None
    assert "private" not in serialize_message(loaded)
    assert "unknown" not in message_to_public_dict(loaded)["request_metrics"]
    checkpoint = Checkpoint(1, "summary")
    assert checkpoint.digest("sid", [loaded]) == checkpoint.digest("sid", [original])
    for bad in ("private", True, -1, {}):
        row["request_metrics"]["input_tokens"] = bad
        recovered = deserialize_message(json.dumps(row))
        assert recovered.request_metrics is None
        assert recovered.parts == original.parts


def test_round_trip_without_signature_and_empty_parts_keeps_identity() -> None:
    msg = NeutralMessage(
        "assistant", (ThinkingPart(thinking="plain thinking", signature=None),)
    )
    assert deserialize_message(serialize_message(msg)) == msg
    empty = NeutralMessage("assistant", ())
    assert deserialize_message(serialize_message(empty)) == empty


@pytest.mark.parametrize(
    "choice",
    [
        ThinkingChoice(label="thinking: high", kind="effort", effort="high"),
        ThinkingChoice(label="thinking: on", kind="toggle", enabled=True),
        ThinkingChoice(label="thinking: 8192", kind="budget", budget_tokens=8192),
    ],
)
def test_thinking_round_trip_covers_every_kind(choice: ThinkingChoice) -> None:
    raw = serialize_thinking(choice)
    assert json.loads(raw)["v"] == PAYLOAD_VERSION
    assert deserialize_thinking(raw) == choice


def test_adapter_wire_encoding_matches_after_restore(config_dir: Path) -> None:
    """A restored history encodes to the exact wire messages of the live one."""
    from snow_agent.core.model_adapter import build_adapter

    history = _rich_history()
    for protocol in ("anthropic", "openai"):
        adapter = build_adapter(_entry(protocol))
        restored = [
            deserialize_message(serialize_message(msg))
            for msg in history
        ]
        assert adapter.encode_history(restored) == adapter.encode_history(history)


def test_session_id_format_and_validation() -> None:
    sid = new_session_id()
    assert validate_session_id(sid) == sid
    assert len(sid) == 18 and sid.startswith("s-")
    for bad in ("../escape", "t-0123456789abcdef", "s-UPPER", "", "s-短", None, 123):
        with pytest.raises(SnowError) as err:
            validate_session_id(bad)
        assert err.value.code == "session_not_found"


def test_derived_metadata_and_tool_count() -> None:
    assert derive_session_title("  a  b\nsecond ") == "a b second"
    long = "字" * 100
    assert len(derive_session_title(long)) == 80
    assert derive_session_title(long).endswith("…")
    assert derive_session_summary("", [{"path": "a", "change": "created"}]) == "<1> file(s) changed"
    assert derive_session_summary("", []) == "(empty reply)"
    assert derive_session_summary("reply text", []) == "reply text"
    assert len(derive_turn_preview("x" * 500)) == MAX_PREVIEW_CHARS
    assert count_tool_calls(_rich_history()) == 2


def test_session_excerpts_use_the_plain_text_prefix() -> None:
    reply = "**这场会定的：**\n发布日期：周五\n代号：海盐"
    expected = "这场会定的： 发布日期：周五 代号：海盐"
    assert derive_session_summary(reply, []) == expected
    assert derive_turn_preview(reply) == expected
    assert derive_session_summary("## **已完成**", []) == "已完成"
    prompt = "# 发布计划\n\n> - 核对 `foo_bar`，见[说明](https://example.com)。"
    assert derive_session_title(prompt) == "发布计划 核对 foo_bar，见说明。"
    assert derive_turn_preview(prompt) == derive_session_title(prompt)

    long_reply = "**标题**\n" + "字" * 200
    plain = "标题 " + "字" * 200
    assert derive_session_summary(long_reply, []) == plain[:MAX_SUMMARY_CHARS - 1] + "…"
    assert derive_turn_preview(long_reply) == plain[:MAX_PREVIEW_CHARS - 1] + "…"


# ---- corruption and version guards --------------------------------------------------


def test_deserialize_rejects_damaged_documents(config_dir: Path) -> None:
    bad_docs = [
        "not json at all",
        json.dumps([1, 2]),
        json.dumps({"v": 1, "role": "system", "parts": []}),
        json.dumps({"v": 1, "role": "user", "parts": {}}),
        json.dumps({"v": 1, "role": "user", "parts": [{"type": "text"}]}),
        json.dumps({"v": 1, "role": "user", "parts": [{"type": "unknown"}]}),
        json.dumps(
            {"v": 1, "role": "tool", "parts": [{"type": "tool_result", "call_id": "c"}]}
        ),
        json.dumps(
            {
                "v": 1,
                "role": "assistant",
                "parts": [
                    {
                        "type": "tool_call",
                        "call_id": "c",
                        "name": "n",
                        "arguments": 3,
                        "raw_args": "{}",
                    }
                ],
            }
        ),
        json.dumps(
            {
                "v": 1,
                "role": "assistant",
                "parts": [{"type": "tool_call", "call_id": "c", "name": "n"}],
            }
        ),
    ]
    for doc in bad_docs:
        with pytest.raises(SnowError) as err:
            deserialize_message(doc)
        assert err.value.code == "session_corrupt"


def test_higher_versions_are_refused_without_touching_the_file(config_dir: Path) -> None:
    store = SessionStore()
    store.commit_turn(
        session_id="s-" + "1" * 16,
        cwd="/tmp/ws",
        model_id="m",
        thinking=None,
        user_text="q",
        reply="r",
        files=[],
        delta_messages=_pair("q", "r"),
    )
    db = store.db_path
    before = db.read_bytes()
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE meta SET value='99' WHERE key='schema_version'")
    with pytest.raises(SnowError) as err:
        store.list_sessions()
    assert err.value.code == "session_store_version_too_new"
    with pytest.raises(SnowError) as err:
        store.load_session("s-" + "1" * 16)
    assert err.value.code == "session_store_version_too_new"
    assert db.read_bytes() == before

    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE meta SET value=? WHERE key='schema_version'", (SESSION_SCHEMA_VERSION,)
        )
        conn.execute("UPDATE session_messages SET payload_version=2")
    with pytest.raises(SnowError) as err:
        store.load_session("s-" + "1" * 16)
    assert err.value.code == "session_store_version_too_new"


def test_schema_module_reads_version_and_refuses_higher(config_dir: Path) -> None:
    store = SessionStore()
    store.init()
    with store.connect() as conn:
        assert read_schema_version(conn) == SESSION_SCHEMA_VERSION
        conn.execute("DROP TABLE session_messages")
    # initialize is idempotent and repairs a partially damaged new store.
    with store.connect() as conn:
        initialize_session_schema(conn, store.db_path)
        assert read_schema_version(conn) == SESSION_SCHEMA_VERSION


def test_v7_upgrade_preserves_pending_and_derives_old_titles_on_read(config_dir: Path):
    store = SessionStore()
    sid, paused = new_session_id(), new_session_id()
    store.commit_turn(
        session_id=sid, cwd=str(config_dir), model_id="m", thinking=None, files=[],
        user_text="first", reply="done", delta_messages=_pair("first", "done"),
    )
    request = PendingRequest(
        Recovery("budget"), tuple(_rich_history()[:-1]), (), "pending", "auto",
    )
    store.save_pending_request(paused, str(config_dir), "m", None, request)
    with sqlite3.connect(store.db_path) as db:
        db.execute("DROP TABLE session_unfinished_turns")
        db.execute("UPDATE meta SET value='7' WHERE key='schema_version'")
        db.execute("UPDATE sessions SET title=NULL WHERE session_id=?", (sid,))

    assert store.load_session(paused).pending == request
    assert store.load_session(sid).title == "first"
    assert store.show_session(sid)["session"].title == "first"
    assert {r.title for r in store.list_sessions()["sessions"]} == {"first", "pending"}
    backup, = config_dir.glob("*.v7-backup-*")
    assert_private(backup, 0o600)
    with sqlite3.connect(backup) as db:
        assert not db.execute("PRAGMA table_info(session_unfinished_turns)").fetchall()
    with store.connect() as db:
        assert read_schema_version(db) == SESSION_SCHEMA_VERSION == 8
        raw = db.execute("SELECT title FROM sessions WHERE session_id=?", (sid,)).fetchone()
        assert raw[0] is None


def test_unfinished_is_lossless_and_exclusive_with_quota_state(config_dir: Path):
    store = SessionStore()
    sid = new_session_id()
    choice = ThinkingChoice(label="high", kind="effort", effort="high")
    request = PendingRequest(
        None, tuple(_rich_history()[:-1]), (FileChange("a.md", "created"),),
        "first question", "auto", "goal",
    )
    boundary = UnfinishedTurn("running", request, "m", choice)
    store.save_unfinished_turn(sid, cwd=str(config_dir), unfinished=boundary)
    assert_private(store.db_path, 0o600)
    loaded = store.load_session(sid, include_turns=True)
    assert loaded.messages == loaded.turns == ()
    assert loaded.turn_count == loaded.message_count == 0
    assert loaded.pending is None
    assert loaded.unfinished == replace(
        boundary, created_at=loaded.created_at, updated_at=loaded.updated_at,
    )
    listed, = store.list_sessions()["sessions"]
    assert listed.title == "first question"
    assert listed.summary == "Let me inspect that file."
    with sqlite3.connect(store.db_path) as db:
        db.execute("UPDATE sessions SET title=NULL WHERE session_id=?", (sid,))
    shown = store.show_session(sid, include_messages=True)
    assert shown["session"].title == "first question"
    assert shown["messages"] == ()
    preview = shown["unfinished"]
    assert preview["tool_call_count"] == 2
    assert preview["reply_preview"] == listed.summary
    assert preview["files"] == [{"path": "a.md", "change": "created"}]
    assert "step-by-step" not in json.dumps(preview)
    assert store.model_favorites(config_dir / "models.yaml", ["m"]).ranked == ()
    paused = replace(request, recovery=Recovery("budget"))
    store.save_pending_request(sid, str(config_dir), "m", choice, paused)
    assert store.load_session(sid).pending == paused
    assert "unfinished" not in store.show_session(sid)
    store.save_unfinished_turn(
        sid, cwd=str(config_dir), unfinished=replace(boundary, state="limit_cancelled"),
    )
    assert store.load_session(sid).unfinished.request == request
    assert not store.has_pending_request(sid)
    assert not store.discard_unfinished_turn(sid)
    assert store.get_session_meta(sid) is None


# ---- atomicity ------------------------------------------------------------------------


def test_commit_turn_is_atomic_and_counts_match(config_dir: Path) -> None:
    store = SessionStore()
    sid = "s-" + "2" * 16
    store.commit_turn(
        session_id=sid,
        cwd="/tmp/ws",
        model_id="m1",
        thinking=None,
        user_text="first question",
        reply="first reply",
        files=[{"path": "a.py", "change": "created"}],
        delta_messages=_pair("first question", "first reply"),
    )
    # A second commit keeps the title (set once) and appends the delta.
    store.commit_turn(
        session_id=sid,
        cwd="/tmp/ws",
        model_id="m2",
        thinking=None,
        user_text="second question",
        reply="second reply",
        files=[],
        delta_messages=_pair("second question", "second reply"),
    )
    meta = store.get_session_meta(sid)
    assert (meta.turn_count, meta.message_count) == (2, 4)
    assert meta.title == "first question"
    assert meta.summary == "second reply"
    assert meta.model_id == "m2"
    loaded = store.load_session(sid)
    assert [m.parts[0].text for m in loaded.messages] == [
        "first question",
        "first reply",
        "second question",
        "second reply",
    ]


def test_degenerate_delta_is_refused_and_leaves_no_rows(config_dir: Path) -> None:
    store = SessionStore()
    sid = "s-" + "3" * 16
    with pytest.raises(SnowError) as err:
        store.commit_turn(
            session_id=sid,
            cwd="/tmp/ws",
            model_id="m",
            thinking=None,
            user_text="q",
            reply="r",
            files=[],
            delta_messages=_pair("q", "r")[:1],
        )
    assert err.value.code == "session_corrupt"
    assert store.get_session_meta(sid) is None


def test_commit_rollback_on_injected_failure_leaves_previous_turn(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SessionStore()
    sid = "s-" + "4" * 16
    store.commit_turn(
        session_id=sid,
        cwd="/tmp/ws",
        model_id="m",
        thinking=None,
        user_text="q1",
        reply="r1",
        files=[],
        delta_messages=_pair("q1", "r1"),
    )
    path = config_dir / "sessions" / f"{sid}.jsonl"
    before = path.read_bytes()
    request = PendingRequest(None, tuple(_pair("q2", "partial")), (), "q2", "auto")
    store.save_unfinished_turn(
        sid, cwd="/tmp/ws", unfinished=UnfinishedTurn("running", request, "m", None),
    )
    # Corrupt the codec seam mid-transaction: the store must roll back whole.
    from snow_agent.core import agent_session_store as store_module

    real_serialize = store_module.serialize_message

    def broken(msg):
        if msg.role == "assistant":
            raise sqlite3.OperationalError("injected disk failure")
        return real_serialize(msg)

    monkeypatch.setattr(store_module, "serialize_message", broken)
    with pytest.raises(SnowError) as err:
        store.commit_turn(
            session_id=sid,
            cwd="/tmp/ws",
            model_id="m",
            thinking=None,
            user_text="q2",
            reply="r2",
            files=[],
            delta_messages=_pair("q2", "r2"),
        )
    assert err.value.code == "session_persist_failed"
    meta = store.get_session_meta(sid)
    assert meta.turn_count == 1
    assert path.read_bytes() == before
    loaded = store.load_session(sid)
    assert [m.parts[0].text for m in loaded.messages] == ["q1", "r1"]
    assert loaded.unfinished.request == request
    assert store.discard_unfinished_turn(sid)
    assert store.load_session(sid).summary == "r1"


def test_new_session_writes_nothing_without_input(config_dir: Path) -> None:
    store = SessionStore()
    sid = new_session_id()
    # No commit call: no database file and no lock file for this session.
    assert store.get_session_meta(sid) is None
    assert not (config_dir / DB_FILENAME).exists()
    assert not (config_dir / LOCK_DIRNAME / f"{sid}.lock").exists()


def test_controller_preserves_cancelled_turn_and_commits_resumed_delta(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Resuming restores partial output and commits the delta without the primer."""
    import asyncio

    from snow_agent.core import agent_loop as loop_module
    from snow_agent.core.agent_loop import AgentSession
    from snow_agent.core.agent_sessions import SessionPersistenceController
    from snow_agent.core.agent_tools import WorkspaceTools
    from snow_agent.core.model_adapter import (
        AssistantDone,
        StreamDone,
    )
    from snow_agent.core.model_adapter import TextDelta as AdapterTextDelta

    class CancelAfterFirstChunk:
        def __init__(self, entry, session_id=None):
            self.entry = entry

        async def stream(self, history, tools, api_key, *, thinking=None):
            yield AdapterTextDelta("partial ")
            await asyncio.sleep(5)
            yield AssistantDone({"role": "assistant", "content": "never"})

    class FinishImmediately:
        def __init__(self, entry, session_id=None):
            self.entry = entry

        async def stream(self, history, tools, api_key, *, thinking=None):
            yield AssistantDone({"role": "assistant", "content": "final answer"})
            yield StreamDone()

    store = SessionStore()
    workspace = config_dir.parent / "ws"
    workspace.mkdir()
    controller = SessionPersistenceController(
        store=store,
        session_id=new_session_id(),
        cwd=str(workspace),
        entry=_entry("openai"),
        thinking=None,
        lock=None,
        persisted=False,
        mode="run",
    )
    tools = WorkspaceTools(workspace)

    monkeypatch.setattr(loop_module, "build_adapter", CancelAfterFirstChunk)
    session = AgentSession(_entry("openai"), tools, primer="PRIMER-TEXT")

    async def run_and_cancel():
        consumed = []
        agen = controller.run_turn(session, "hello world", "key")
        async for event in agen:
            consumed.append(type(event).__name__)
            if consumed[-1] == "TextDelta":
                session.cancel()
        return consumed

    assert "TurnCancelled" in asyncio.run(run_and_cancel())
    assert controller.persisted
    saved = store.load_session(controller.session_id)
    assert saved.messages == session.conversation_history == ()
    assert saved.unfinished.state == "cancelled"
    assert saved.unfinished.request.messages[-1].display_text() == "partial "

    # A finished turn commits the delta minus the primer.
    monkeypatch.setattr(loop_module, "build_adapter", FinishImmediately)
    session2 = AgentSession(_entry("openai"), tools, primer="PRIMER-TEXT")

    async def run_finished():
        async for _event in controller.run_turn(session2, "hello world", "key", resume=True):
            pass

    asyncio.run(run_finished())
    result = controller.commit_finished_turn(
        session2,
        user_text="hello world",
        reply="final answer",
        files=[],
        entry=session2.entry,
        thinking=None,
    )
    assert result["turn_no"] == 1
    assert controller.persisted
    stored = controller.store.load_session(controller.session_id)
    texts = [part.text for msg in stored.messages for part in msg.parts]
    assert "PRIMER-TEXT" not in texts  # the primer is never persisted
    assert texts == ["hello world", "partial ", "final answer"]
    assert stored.unfinished is None
    controller.close()
    assert controller.lock is None


def test_restored_session_does_not_duplicate_the_primer(config_dir: Path) -> None:
    from snow_agent.core.agent_loop import AgentSession
    from snow_agent.core.agent_tools import WorkspaceTools

    workspace = config_dir.parent / "ws"
    workspace.mkdir()
    tools = WorkspaceTools(workspace)
    history = _pair("earlier question", "earlier reply")
    session = AgentSession(
        _entry("openai"), tools, primer="FRESH-PRIMER", initial_history=history
    )
    assert session.primer_count == 1
    texts = [part.text for msg in session.conversation_history for part in msg.parts]
    assert texts == ["earlier question", "earlier reply"]
    assert "FRESH-PRIMER" not in texts
    assert session.history_len == 3  # primer + two restored messages
    assert [part.text for part in session.history[0].parts] == ["FRESH-PRIMER"]


# ---- exclusive locks -------------------------------------------------------------------


def test_lock_reentry_and_holder_metadata(config_dir: Path) -> None:
    sid = "s-" + "5" * 16
    lock = SessionLock(sid)
    lock.acquire(mode="chat")
    try:
        assert is_session_locked(sid)
        with pytest.raises(SnowError) as err:
            SessionLock(sid).acquire(mode="run")
        assert err.value.code == "session_in_use"
        holder = json.loads(lock.path.read_text(encoding="utf-8"))
        assert holder["pid"] == os.getpid()
        assert holder["mode"] == "chat"
        assert holder["started_at"]
    finally:
        lock.release()
    assert not is_session_locked(sid)


def test_cross_process_lock_conflict_and_sigkill_recovery(config_dir: Path) -> None:
    store = SessionStore()
    sid = "s-" + "6" * 16
    store.commit_turn(
        session_id=sid,
        cwd="/tmp/ws",
        model_id="m",
        thinking=None,
        user_text="q",
        reply="r",
        files=[],
        delta_messages=_pair("q", "r"),
    )
    holder = textwrap.dedent(
        f"""
        import os, sys, time
        from snow_agent.core.platform_locks import lock_fd
        fd = os.open({str(store.lock_dir / (sid + '.lock'))!r}, os.O_CREAT | os.O_RDWR, 0o600)
        assert lock_fd(fd, blocking=False)
        os.write(fd, ('{{"pid": %d, "mode": "chat"}}' % os.getpid()).encode())
        sys.stderr.write("held\\n"); sys.stderr.flush()
        time.sleep(60)
        """
    )
    proc = subprocess.Popen([sys.executable, "-c", holder], stderr=subprocess.PIPE)
    try:
        proc.stderr.readline()
        with pytest.raises(SnowError) as err:
            SessionLock(sid).acquire(mode="run")
        assert err.value.code == "session_in_use"
        assert err.value.details["holder_pid"] == proc.pid
        assert err.value.details["holder_mode"] == "chat"
        # A held session refuses deletion and surfaces in listings as active.
        with pytest.raises(SnowError) as err:
            store.delete_session(sid)
        assert err.value.code == "session_in_use"
        assert store.list_sessions()["sessions"][0].active is True
    finally:
        proc.kill()
        proc.wait()
    # The kernel dropped the lock with the killed process: immediate recovery.
    acquired = SessionLock(sid).acquire(mode="run")
    acquired.release()
    assert store.delete_session(sid)["deleted"] is True
    assert not any(store.lock_dir.iterdir())


def test_delete_removes_the_lock_file_and_all_rows(config_dir: Path) -> None:
    store = SessionStore()
    sid = "s-" + "7" * 16
    store.commit_turn(
        session_id=sid,
        cwd="/tmp/ws",
        model_id="m",
        thinking=None,
        user_text="q",
        reply="r",
        files=[],
        delta_messages=_pair("q", "r"),
    )
    request = PendingRequest(None, tuple(_pair("q2", "partial")), (), "q2", "auto")
    store.save_unfinished_turn(
        sid, cwd="/tmp/ws", unfinished=UnfinishedTurn("cancelled", request, "m", None),
    )
    partial = config_dir / "sessions" / f"partial-{sid}-attempt.jsonl"
    partial.touch()
    assert store.delete_session(sid)["deleted"] is True
    assert store.get_session_meta(sid) is None
    with sqlite3.connect(store.db_path) as db:
        assert db.execute("SELECT COUNT(*) FROM session_unfinished_turns").fetchone() == (0,)
    assert not partial.exists()
    assert not (store.lock_dir / f"{sid}.lock").exists()
    assert not (config_dir / "sessions" / f"{sid}.jsonl").exists()
    with pytest.raises(SnowError) as err:
        store.delete_session(sid)
    assert err.value.code == "session_not_found"


# ---- object isolation: sessions vs delegated tasks -------------------------------------


def test_session_store_and_task_store_are_fully_isolated(config_dir: Path) -> None:
    from snow_agent.core.task_store import TaskStore

    sid = "s-" + "8" * 16
    store = SessionStore()
    store.commit_turn(
        session_id=sid,
        cwd="/tmp/ws",
        model_id="m",
        thinking=None,
        user_text="q",
        reply="r",
        files=[],
        delta_messages=_pair("q", "r"),
    )
    tasks = TaskStore()
    tasks.init()
    # Two databases, two lock directories, no shared ids.
    assert store.db_path.name == DB_FILENAME
    assert tasks.db_path.name == "tasks.sqlite3"
    assert store.lock_dir.name == LOCK_DIRNAME
    assert tasks.locks_dir.name == "locks"
    assert store.get_session_meta(sid) is not None
    with sqlite3.connect(tasks.db_path) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
    assert "sessions" not in tables and "session_messages" not in tables
    # Deleting the session leaves the task store untouched and vice versa.
    store.delete_session(sid)
    with sqlite3.connect(tasks.db_path) as conn:
        assert conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()


# ---- keyset pagination -------------------------------------------------------------------


def test_keyset_pagination_is_stable_with_same_second_records(config_dir: Path) -> None:
    store = SessionStore()
    ids = []
    for index in range(7):
        sid = "s-" + f"{index:016x}"
        ids.append(sid)
        store.commit_turn(
            session_id=sid,
            cwd=f"/tmp/ws{index % 2}",
            model_id="m",
            thinking=None,
            user_text=f"q{index}",
            reply="r",
            files=[],
            delta_messages=_pair(f"q{index}", "r"),
        )
    page = store.list_sessions(limit=3)
    collected = [item.session_id for item in page["sessions"]]
    cursor = page["pagination"]["next_cursor"]
    while cursor is not None:
        page = store.list_sessions(limit=3, cursor=cursor)
        collected.extend(item.session_id for item in page["sessions"])
        cursor = page["pagination"]["next_cursor"]
    assert sorted(collected) == sorted(ids)
    assert len(set(collected)) == len(ids)

    # The cursor is bound to its --cwd filter (it was taken unfiltered).
    unfiltered_cursor = store.list_sessions(limit=3)["pagination"]["next_cursor"]
    with pytest.raises(SnowError) as err:
        store.list_sessions(limit=3, cursor=unfiltered_cursor, cwd="/tmp/ws0")
    assert err.value.code == "invalid_option_value"
    with pytest.raises(SnowError) as err:
        store.list_sessions(cursor="broken-cursor")
    assert err.value.code == "invalid_option_value"

    # --cwd filters without losing records.
    expected = [ids[index] for index in range(7) if index % 2 == 1]
    seen = []
    page = store.list_sessions(limit=2, cwd="/tmp/ws1")
    seen.extend(item.session_id for item in page["sessions"])
    while page["pagination"]["next_cursor"]:
        page = store.list_sessions(
            limit=2, cwd="/tmp/ws1", cursor=page["pagination"]["next_cursor"]
        )
        seen.extend(item.session_id for item in page["sessions"])
    assert sorted(seen) == sorted(expected)


def test_list_on_missing_store_is_empty_and_creates_nothing(config_dir: Path) -> None:
    store = SessionStore()
    result = store.list_sessions()
    assert result["sessions"] == []
    assert result["pagination"]["has_more"] is False
    assert not store.db_path.exists()


def test_model_favorites_rank_committed_turns_and_merge_pins(config_dir: Path) -> None:
    store = SessionStore()
    path = config_dir / "models.yaml"
    ids = set("abcdefgh")
    assert store.model_favorites(path, ids).frequent == ()
    assert not store.db_path.exists()
    for number, sequence in enumerate(("abcdefg", "bcaaxxx")):
        for entry in sequence:
            store.commit_turn(
                session_id="s-" + str(number) * 16, cwd=f"/tmp/ws{number}",
                model_id=entry, thinking=None, user_text="q", reply="r",
                files=[], delta_messages=_pair("q", "r"),
            )
    # x is no longer configured. c and b tie, so more recently used c wins.
    assert store.model_favorites(path, ids).frequent == tuple("acbgfe")
    store.set_model_pin(path, ids, "d", pinned=True)
    SessionStore().set_model_pin(path, ids, "h", pinned=True)
    store.set_model_pin(path, ids, "c", pinned=True)
    favorites = store.model_favorites(path, ids)
    assert favorites.pinned == tuple("dhc")
    assert favorites.frequent == tuple("dhcabg")
    assert store.model_favorites(path, ids - {"d"}).frequent == tuple("hcabgf")
    assert store.model_favorites(path.with_name("other.yaml"), ids).pinned == ()
    store.delete_session("s-" + "1" * 16)
    assert store.model_favorites(path, ids).frequent == tuple("dhcgfe")


def test_jsonl_index_tail_repair_limited_reads_and_integrity(config_dir):
    store = SessionStore()
    sid = new_session_id()
    args = {
        "session_id": sid, "cwd": "/tmp", "model_id": "m", "thinking": None,
        "user_text": "q", "reply": "r", "files": [],
    }
    history = _rich_history()
    store.commit_turn(**args, delta_messages=history)
    path = config_dir / "sessions" / f"{sid}.jsonl"
    assert_private(path, 0o600)
    assert_private(path.parent, 0o700)
    lines = path.read_bytes().splitlines(keepends=True)
    assert lines == [(serialize_message(m) + "\n").encode() for m in history]
    with sqlite3.connect(store.db_path) as db:
        rows = db.execute(
            "SELECT byte_offset, byte_length FROM session_messages ORDER BY msg_index"
        ).fetchall()
        assert [path.read_bytes()[pos:pos + size] for pos, size in rows] == lines
        columns = {r[1] for r in db.execute("PRAGMA table_info(session_messages)")}
        assert "payload_json" not in columns
    with path.open("ab") as out:
        out.write(b'{"unfinished":')
    assert store.load_session(sid).messages == tuple(history)
    store.commit_turn(**args, delta_messages=_pair("next", "done"))
    assert len(path.read_bytes().splitlines()) == len(history) + 2
    with path.open("r+b") as out:
        out.write(b"!")
    page = store.show_session(sid, include_messages=True, limit=1)
    assert page["messages"][0]["role"] == "assistant"
    # The original tool result is independently addressable by its line.
    assert list(store.jsonl_range(sid, 3, 4)) == [serialize_message(history[3])]
    with pytest.raises(SnowError, match="JSONL"):
        store.load_session(sid)
    path.unlink()
    assert store.list_sessions()["sessions"][0].turn_count == 2
    with pytest.raises(SnowError) as err:
        store.commit_turn(**args, delta_messages=_pair("lost", "lost"))
    assert err.value.code == "session_corrupt"
    assert not path.exists()


def test_v4_payload_migration_rolls_back_and_retries(config_dir):
    store = SessionStore()
    store.init()
    sid = new_session_id()
    history = _rich_history()
    with sqlite3.connect(store.db_path) as db:
        db.execute("UPDATE meta SET value='4' WHERE key='schema_version'")
        db.execute("DROP TABLE session_messages")
        db.execute(
            "CREATE TABLE session_messages(session_id,turn_no,msg_index,role,"
            "payload_version,payload_json,created_at)"
        )
        db.execute(
            "INSERT INTO sessions(session_id,seq,cwd,model_id,turn_count,message_count,"
            "created_at,updated_at) VALUES(?,1,'/tmp','m',1,?,'now','now')", (sid, len(history)),
        )
        db.executemany(
            "INSERT INTO session_messages VALUES(?,1,?,?,1,?,'now')",
            ((sid, i, msg.role, serialize_message(msg)) for i, msg in enumerate(history)),
        )
        db.execute("UPDATE session_messages SET payload_version=999 WHERE msg_index=2")
    path = config_dir / "sessions" / f"{sid}.jsonl"
    with pytest.raises(SnowError) as err:
        store.init()
    assert err.value.code == "session_store_version_too_new"
    assert not path.exists()
    with sqlite3.connect(store.db_path) as db:
        assert db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone() == ("4",)
        db.execute("UPDATE session_messages SET payload_version=1")
    path.write_bytes(b"unrelated")
    with pytest.raises(SnowError, match="JSONL"):
        store.init()
    assert path.read_bytes() == b"unrelated"
    # Simulate a crash halfway through exporting a Unicode record.
    path.write_bytes(serialize_message(history[0]).encode()[:-8])
    assert store.load_session(sid).messages == tuple(history)
    assert path.is_file()
    assert any(config_dir.glob("*.v4-backup-*"))
    with sqlite3.connect(store.db_path) as db:
        assert not db.execute(
            "SELECT name FROM sqlite_master WHERE name='legacy_session_messages'"
        ).fetchall()
