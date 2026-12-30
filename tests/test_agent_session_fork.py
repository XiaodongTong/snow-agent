"""Unit and integration tests for turn-prefix session forking."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest

from snow_agent.core import agent_buddy_store, agent_loop
from snow_agent.core.agent_models import ThinkingChoice
from snow_agent.core.agent_plan import AUTO, PLAN
from snow_agent.core.agent_recovery import PendingRequest, Recovery
from snow_agent.core.agent_runtime import (
    INTERACTIVE_CAPABILITIES,
    AgentRuntime,
    ForkTurnItem,
    RuntimeSpec,
)
from snow_agent.core.agent_session_codec import new_session_id
from snow_agent.core.agent_session_fork import fork_session, list_fork_turns
from snow_agent.core.agent_session_jsonl import history_path
from snow_agent.core.agent_session_store import SessionStore
from snow_agent.core.agent_summary import FIELDS, Checkpoint, validate_summary
from snow_agent.core.chat_wire import COMMANDS, pack, unpack
from snow_agent.core.errors import SnowError
from snow_agent.core.model_messages import (
    NeutralMessage,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolResultPart,
    neutral_user_message,
)
from snow_agent.runtime.chat_clients import ChatClients
from test_agent_runtime import _reply, _ScriptedAdapter, _write_models_yaml


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SessionStore:
    cfg = tmp_path / "config"
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(cfg))
    return SessionStore(cfg)


def _turn_delta(
    user_text: str,
    reply_text: str,
    *,
    with_tool: bool = False,
    thinking_text: str | None = None,
) -> tuple[NeutralMessage, ...]:
    msgs: list[NeutralMessage] = [neutral_user_message(user_text)]
    if with_tool:
        msgs.append(
            NeutralMessage(
                "assistant",
                (
                    ToolCallPart(
                        call_id="call_1",
                        name="Read",
                        arguments={"path": "app.py"},
                        raw_args='{"path":"app.py"}',
                    ),
                ),
            )
        )
        msgs.append(
            NeutralMessage(
                "tool",
                (ToolResultPart(call_id="call_1", name="Read", content='{"ok":true}'),),
            )
        )
    parts = []
    if thinking_text is not None:
        parts.append(ThinkingPart(thinking=thinking_text))
    parts.append(TextPart(reply_text))
    msgs.append(NeutralMessage("assistant", tuple(parts)))
    return tuple(msgs)


def _make_checkpoint(covered: int, *, note: str = "summary") -> Checkpoint:
    doc = {"through": covered, **dict.fromkeys(FIELDS, "")}
    doc["objective_and_constraints"] = f"{note} [msg:0]"
    text = validate_summary(json.dumps(doc, separators=(",", ":")), covered)
    return Checkpoint(covered, text)


def _seed_three_turns(
    store: SessionStore,
    workspace: Path,
    *,
    worktree: dict | None = None,
) -> str:
    sid = new_session_id()
    low = ThinkingChoice(label="low", kind="effort", effort="low")
    high = ThinkingChoice(label="high", kind="effort", effort="high")

    store.commit_turn(
        session_id=sid,
        cwd=str(workspace),
        model_id="m1",
        thinking=low,
        user_text="First line\nSecond line of prompt 1",
        reply="Reply one line A\nReply one line B",
        files=[{"path": "a.py", "change": "modified"}],
        delta_messages=_turn_delta(
            "First line\nSecond line of prompt 1",
            "Reply one line A\nReply one line B",
            with_tool=True,
            thinking_text="internal chain of thought",
        ),
        transcript="rendered-turn-1",
        worktree=worktree,
    )
    store.commit_turn(
        session_id=sid,
        cwd=str(workspace),
        model_id="m2",
        thinking=high,
        user_text="Prompt two",
        reply="Reply two full body",
        files=[{"path": "b.py", "change": "created"}],
        delta_messages=_turn_delta("Prompt two", "Reply two full body"),
        transcript="rendered-turn-2",
        worktree=worktree,
    )
    store.commit_turn(
        session_id=sid,
        cwd=str(workspace),
        model_id="m1",
        thinking=None,
        user_text="Prompt three",
        reply="Reply three full body",
        files=[],
        delta_messages=_turn_delta("Prompt three", "Reply three full body"),
        transcript="rendered-turn-3",
        worktree=worktree,
    )
    return sid


def test_list_fork_turns_empty_and_populated(store: SessionStore, tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    # Nonexistent database returns ().
    assert list_fork_turns(store, new_session_id()) == ()

    sid = _seed_three_turns(store, workspace)
    turns = list_fork_turns(store, sid)
    assert len(turns) == 3
    assert [t.turn_no for t in turns] == [1, 2, 3]
    assert turns[0].model_id == "m1"
    assert turns[0].user_text == "First line\nSecond line of prompt 1"
    assert turns[0].reply_text == "Reply one line A\nReply one line B"
    assert "internal chain of thought" not in turns[0].reply_text
    assert turns[0].tool_call_count == 1
    assert turns[0].files == ({"path": "a.py", "change": "modified"},)
    assert turns[1].model_id == "m2"
    assert turns[1].reply_text == "Reply two full body"
    assert turns[2].user_text == "Prompt three"
    assert turns[2].files == ()

    # Pending-only session (0 completed turns) returns ().
    pending_sid = new_session_id()
    store.save_pending_request(
        pending_sid,
        str(workspace),
        "m1",
        None,
        PendingRequest(
            user_text="pending before turn 1",
            messages=(neutral_user_message("pending before turn 1"),),
            files=(),
            mode="auto",
            recovery=Recovery(kind="minute"),
        ),
    )
    assert list_fork_turns(store, pending_sid) == ()


def test_fork_session_prefix_full_and_first_turn(store: SessionStore, tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    wt = {
        "repo_root": str(workspace),
        "worktree_path": str(workspace / ".wt"),
        "branch": "snow/feat",
        "base_ref": "main",
        "managed": True,
    }
    sid = _seed_three_turns(store, workspace, worktree=wt)
    source_before = store.load_session(sid, include_turns=True)
    active_thinking = ThinkingChoice(label="medium", kind="effort", effort="medium")

    # Fork at turn 2 with an active model & thinking different from turn 2's historical model.
    fork2 = fork_session(store, sid, 2, model_id="m-active", thinking=active_thinking)
    assert fork2 != sid
    loaded2 = store.load_session(fork2, include_turns=True)
    assert loaded2.turn_count == 2
    assert loaded2.model_id == "m-active"
    assert loaded2.thinking == active_thinking
    assert loaded2.cwd == str(workspace.resolve())
    assert loaded2.worktree == wt
    assert loaded2.title == "Fork · First line Second line of prompt 1"
    assert loaded2.summary == "Reply two full body"
    assert len(loaded2.turns) == 2
    assert [t.transcript for t in loaded2.turns] == ["rendered-turn-1", "rendered-turn-2"]
    # Turn 1 had 4 messages (user, tool_call, tool_result, assistant), turn 2 had 2 messages.
    assert loaded2.message_count == 6
    assert loaded2.messages == source_before.messages[:6]

    # Historical per-turn model_id is preserved on copied session_turns rows.
    fork2_turns = list_fork_turns(store, fork2)
    assert [t.model_id for t in fork2_turns] == ["m1", "m2"]

    # Fork at turn 1 (first turn only).
    fork1 = fork_session(store, sid, 1)
    loaded1 = store.load_session(fork1, include_turns=True)
    assert loaded1.turn_count == 1
    assert loaded1.message_count == 4
    assert loaded1.model_id == "m1"  # inherited from source session row
    assert loaded1.thinking is None
    assert loaded1.summary == "Reply one line A Reply one line B"

    # Fork at turn 3 (all turns).
    fork3 = fork_session(store, sid, 3)
    loaded3 = store.load_session(fork3, include_turns=True)
    assert loaded3.turn_count == 3
    assert loaded3.messages == source_before.messages

    # Original session is completely untouched.
    source_after = store.load_session(sid, include_turns=True)
    assert source_after == source_before


def test_fork_of_fork_deduplicates_title_prefix(store: SessionStore, tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    sid = _seed_three_turns(store, workspace)
    first_fork = fork_session(store, sid, 2)
    second_fork = fork_session(store, first_fork, 1)

    meta1 = store.get_session_meta(first_fork)
    meta2 = store.get_session_meta(second_fork)
    assert meta1 is not None and meta2 is not None
    assert meta1.title == "Fork · First line Second line of prompt 1"
    assert meta2.title == "Fork · First line Second line of prompt 1"
    assert not meta2.title.startswith("Fork · Fork · ")


def test_fork_session_checkpoint_preserved_or_dropped_by_cutoff(
    store: SessionStore, tmp_path: Path
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    sid = _seed_three_turns(store, workspace)
    loaded = store.load_session(sid)
    # Turn 1 has 4 messages, turn 2 has 2 messages (6 total), turn 3 has 2 messages (8 total).
    # Save a checkpoint covering messages [0, 4) (turn 1).
    cp = _make_checkpoint(4, note="covers turn 1")
    store.save_checkpoint(sid, cp, loaded.messages)
    assert store.load_session(sid).checkpoint is not None

    # Forking at turn 2 (6 messages; covered 4 is a valid internal cut point) preserves & re-signs.
    fork_keep = fork_session(store, sid, 2)
    loaded_keep = store.load_session(fork_keep)
    assert loaded_keep.checkpoint is not None
    assert loaded_keep.checkpoint.end == 4
    assert "covers turn 1" in loaded_keep.checkpoint.text

    # Move checkpoint to cover [0, 6) (turns 1..2).
    cp6 = _make_checkpoint(6, note="covers turns 1 and 2")
    store.save_checkpoint(sid, cp6, loaded.messages)

    # Forking at turn 3 (8 messages > covered 6) preserves the checkpoint.
    fork_keep3 = fork_session(store, sid, 3)
    loaded_keep3 = store.load_session(fork_keep3)
    assert loaded_keep3.checkpoint is not None
    assert loaded_keep3.checkpoint.end == 6

    # Forking at turn 1 (4 messages < covered 6) drops the checkpoint, preserving raw messages.
    fork_drop = fork_session(store, sid, 1)
    loaded_drop = store.load_session(fork_drop)
    assert loaded_drop.checkpoint is None
    assert len(loaded_drop.messages) == 4


def test_fork_session_excludes_pending_and_live_buddies_and_filters_session_forks(
    store: SessionStore, tmp_path: Path
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    sid = _seed_three_turns(store, workspace)

    # Attach a pending recovery request and a live Buddy thread to the source session.
    store.save_pending_request(
        sid,
        str(workspace),
        "m1",
        None,
        PendingRequest(
            user_text="in-flight turn 4",
            messages=(neutral_user_message("in-flight turn 4"),),
            files=(),
            mode="plan",
            recovery=Recovery(kind="minute"),
        ),
    )
    from snow_agent.core.agent_buddy_context import BuddyTurn

    agent_buddy_store.append_buddy_turn(
        store,
        sid,
        str(workspace),
        "m1",
        None,
        name="mentor",
        turn=BuddyTurn(4, _turn_delta("why?", "mentor advice")),
        question="why?",
        reply="mentor advice",
        model_id="m2",
        thinking=None,
    )

    # Fork the source session: pending request & live Buddy threads must NOT be copied.
    forked_main = fork_session(store, sid, 2)
    loaded_main = store.load_session(forked_main, include_turns=True)
    assert loaded_main.pending is None
    assert not any(t.buddy is not None for t in loaded_main.turns)
    assert agent_buddy_store.read_buddy_turns(store, forked_main, "mentor") == []

    # Now create a Buddy-forked session (which writes session_forks with presentations).
    buddy_list = agent_buddy_store.list_buddy_sessions(store, workspace)
    assert len(buddy_list) == 1
    preview = agent_buddy_store.preview_buddy(store, workspace, buddy_list[0]["session_id"])
    buddy_fork_sid = agent_buddy_store.fork_buddy(store, workspace, preview)

    # Buddy-forked session has: turn 1 (main 1), turn 2 (main 2), turn 3 (main 3), turn 4 (buddy).
    # Verify list_fork_turns on the Buddy-forked session is consistent.
    bf_turns = list_fork_turns(store, buddy_fork_sid)
    assert [t.turn_no for t in bf_turns] == [1, 2, 3, 4]
    buddy_turn = next(t for t in bf_turns if t.reply_text == "mentor advice")
    assert buddy_turn.turn_no == 4

    # Fork the Buddy-forked session BEFORE the Buddy turn -> session_forks dropped.
    before_buddy = fork_session(store, buddy_fork_sid, 2)
    loaded_before = store.load_session(before_buddy, include_turns=True)
    assert loaded_before.turn_count == 2
    assert not any(t.buddy is not None for t in loaded_before.turns)
    with store.connect() as conn:
        assert (
            conn.execute(
                "SELECT 1 FROM session_forks WHERE session_id = ?", (before_buddy,)
            ).fetchone()
            is None
        )

    # Fork INCLUDING the Buddy turn -> session_forks entry preserved.
    with_buddy = fork_session(store, buddy_fork_sid, 4)
    loaded_with = store.load_session(with_buddy, include_turns=True)
    assert loaded_with.turn_count == 4
    assert any(t.buddy is not None and t.buddy.reply == "mentor advice" for t in loaded_with.turns)
    # Title does not double-prefix "Fork · Fork ·".
    assert not (loaded_with.title or "").startswith("Fork · Fork · ")


def test_fork_session_validation_and_rollback(store: SessionStore, tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()

    # Nonexistent DB / session -> session_not_found.
    with pytest.raises(SnowError) as exc:
        fork_session(store, new_session_id(), 1)
    assert exc.value.code == "session_not_found"

    # Empty session (0 turns, pending only) -> session_empty.
    empty_sid = new_session_id()
    store.save_pending_request(
        empty_sid,
        str(workspace),
        "m1",
        None,
        PendingRequest(
            user_text="pending",
            messages=(neutral_user_message("pending"),),
            files=(),
            mode="auto",
            recovery=Recovery(kind="minute"),
        ),
    )
    with pytest.raises(SnowError) as exc:
        fork_session(store, empty_sid, 1)
    assert exc.value.code == "session_empty"

    # Out-of-range and bool turn numbers -> invalid_arguments.
    sid = _seed_three_turns(store, workspace)
    for bad in (0, -1, 4, True):
        with pytest.raises(SnowError) as exc:
            fork_session(store, sid, bad)
        assert exc.value.code == "invalid_arguments"
        assert exc.value.message == f"Turn {bad} out of range (1–3)."

    # Atomic rollback: inject SQL failure after JSONL write; no orphan JSONL or rows remain.
    cp = _make_checkpoint(4)
    store.save_checkpoint(sid, cp, store.load_session(sid).messages)
    before_jsonl = set((store.base_dir / "sessions").glob("s-*.jsonl"))
    before_sessions = {s.session_id for s in store.list_sessions()["sessions"]}
    with store.connect() as conn:
        conn.execute(
            "CREATE TRIGGER fail_cp BEFORE INSERT ON session_checkpoints"
            " BEGIN SELECT RAISE(ABORT, 'injected failure'); END"
        )
    with pytest.raises(SnowError) as exc:
        fork_session(store, sid, 2)
    assert exc.value.code == "session_persist_failed"
    assert set((store.base_dir / "sessions").glob("s-*.jsonl")) == before_jsonl
    assert {s.session_id for s in store.list_sessions()["sessions"]} == before_sessions


def test_runtime_fork_ephemeral_and_unsaved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, snow_config
) -> None:
    config, _ = _write_models_yaml(tmp_path)
    fake = _ScriptedAdapter([_reply("unused")])
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: fake)
    spec = RuntimeSpec(capabilities=INTERACTIVE_CAPABILITIES, config_path=config, cwd=tmp_path)

    async def scenario() -> None:
        # Persistence-disabled runtime raises session_unavailable.
        ephemeral = AgentRuntime.open(replace(spec, use_persistence=False))
        try:
            with pytest.raises(SnowError) as exc:
                ephemeral.list_fork_turns()
            assert exc.value.code == "session_unavailable"
            with pytest.raises(SnowError) as exc:
                ephemeral.fork_session(1)
            assert exc.value.code == "session_unavailable"
        finally:
            await ephemeral.close()

        # Unsaved session: list returns (), fork raises session_empty.
        rt = AgentRuntime.open(spec)
        try:
            assert rt.list_fork_turns() == ()
            with pytest.raises(SnowError) as exc:
                rt.fork_session(1)
            assert exc.value.code == "session_empty"
        finally:
            await rt.close()

    asyncio.run(scenario())


def test_runtime_fork_guards_recovery_and_wire_bridge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, snow_config
) -> None:
    config, _ = _write_models_yaml(tmp_path)
    fake = _ScriptedAdapter([
        _reply("reply-one"),
        _reply("reply-two"),
        _reply("reply-three"),
        _reply("branch-reply"),
    ])
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: fake)
    spec = RuntimeSpec(capabilities=INTERACTIVE_CAPABILITIES, config_path=config, cwd=tmp_path)

    async def scenario() -> None:
        rt = AgentRuntime.open(spec)
        try:
            for prompt in ("first prompt", "second prompt", "third prompt"):
                rt.submit(prompt)
                assert (await rt.wait_for_completion()).ok
            parent_id = rt.session_id
            assert parent_id is not None

            # Switch to m2 and Plan mode.
            rt.switch_model(rt.entries[1], None, remember_default=False)
            rt.set_mode(PLAN)

            # Wire protocol: list_fork_turns and fork_session are registered commands,
            # and ForkTurnItem round-trips cleanly through chat_wire pack/unpack.
            assert "list_fork_turns" in COMMANDS
            assert "fork_session" in COMMANDS
            clients = ChatClients(rt, asyncio.Event())
            wire_turns_resp = await clients.command(
                {"name": "list_fork_turns", "args": pack(()), "kwargs": pack({})}
            )
            wire_turns = unpack(wire_turns_resp["result"])
            assert len(wire_turns) == 3
            assert all(isinstance(item, ForkTurnItem) for item in wire_turns)
            assert [item.user_text for item in wire_turns] == [
                "first prompt",
                "second prompt",
                "third prompt",
            ]

            # Fork allowed when paused on rate-limit recovery (completed turns 1..3 persisted).
            store = SessionStore()
            store.save_pending_request(
                parent_id,
                str(tmp_path),
                rt.entry.id,
                rt.thinking,
                PendingRequest(
                    user_text="paused prompt",
                    messages=(neutral_user_message("paused prompt"),),
                    files=(),
                    mode=PLAN,
                    recovery=Recovery(kind="minute"),
                ),
            )
        finally:
            await rt.close()

        reopened = AgentRuntime.open(replace(spec, session_id=parent_id))
        try:
            assert reopened.request_paused is True
            clients = ChatClients(reopened, asyncio.Event())

            # Fork at turn 2 through the host command dispatcher (same path as ChatConnection).
            wire_fork_resp = await clients.command(
                {"name": "fork_session", "args": pack((2,)), "kwargs": pack({})}
            )
            fork_id = unpack(wire_fork_resp["result"])
            assert isinstance(fork_id, str) and fork_id != parent_id
            assert history_path(store.base_dir, fork_id).exists()

            # Switch into the forked session: AUTO mode, active model m2, no pending request.
            info = await reopened.switch_to_resumed(fork_id)
            assert reopened.session_id == fork_id
            assert reopened.mode == AUTO
            assert reopened.entry.id == "m2"
            assert reopened.pending_request is None
            assert info.total_turns == 2

            # Continuing the forked session leaves the parent untouched.
            reopened.submit("branch prompt")
            assert (await reopened.wait_for_completion()).ok
            assert store.load_session(fork_id).turn_count == 3
            assert store.load_session(parent_id).turn_count == 3
            assert "branch-reply" not in str(store.load_session(parent_id).messages)
            assert "branch-reply" in str(store.load_session(fork_id).messages)
        finally:
            await reopened.close()

    asyncio.run(scenario())


def test_runtime_fork_blocked_while_turn_running_or_inbox_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, snow_config
) -> None:
    config, _ = _write_models_yaml(tmp_path)
    gate = asyncio.Event()

    class _SlowAdapter(_ScriptedAdapter):
        async def stream(self, *args, **kwargs):
            if len(self.requests) == 1:
                await gate.wait()
            async for ev in super().stream(*args, **kwargs):
                yield ev

    fake = _SlowAdapter([_reply("one"), _reply("two")])
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: fake)
    spec = RuntimeSpec(capabilities=INTERACTIVE_CAPABILITIES, config_path=config, cwd=tmp_path)

    async def scenario() -> None:
        rt = AgentRuntime.open(spec)
        try:
            rt.submit("turn 1")
            assert (await rt.wait_for_completion()).ok

            # Start turn 2 (blocked on gate) -> fork_session must raise session_switch_blocked.
            rt.submit("turn 2")
            while not rt.turn_running:
                await asyncio.sleep(0.01)
            with pytest.raises(SnowError) as exc:
                rt.fork_session(1)
            assert exc.value.code == "session_switch_blocked"

            # Enqueue a pending message while turn 2 is running, then stop turn 2
            # so turn is idle but inbox still has pending item -> still blocked.
            rt.submit("pending msg")
            rt.stop()
            gate.set()
            await rt.wait_for_completion()
            assert not rt.turn_running
            assert rt.snapshot().pending_items
            with pytest.raises(SnowError) as exc:
                rt.fork_session(1)
            assert exc.value.code == "session_switch_blocked"

            # Recall pending item -> now fork succeeds!
            assert rt.recall_text() == "pending msg"
            fork_id = rt.fork_session(1)
            assert fork_id != rt.session_id
        finally:
            gate.set()
            await rt.close()

    asyncio.run(scenario())


def test_fork_excludes_unfinished_turns_and_preserves_source_boundary(
    tmp_path: Path, snow_config
) -> None:
    from snow_agent.core.agent_unfinished import UnfinishedTurn

    store = SessionStore()
    zero_sid = new_session_id()
    pending = PendingRequest(None, (neutral_user_message("in progress"),), (), "in progress", AUTO)
    store.save_unfinished_turn(
        zero_sid, cwd=str(tmp_path), unfinished=UnfinishedTurn("cancelled", pending, "m1", None),
    )
    assert list_fork_turns(store, zero_sid) == ()
    with pytest.raises(SnowError) as exc:
        fork_session(store, zero_sid, 1)
    assert exc.value.code == "session_empty"

    parent_sid = new_session_id()
    store.commit_turn(
        session_id=parent_sid, cwd=str(tmp_path), model_id="m1", thinking=None,
        user_text="turn one", reply="reply one", files=[],
        delta_messages=_turn_delta("turn one", "reply one"),
    )
    store.save_unfinished_turn(
        parent_sid, cwd=str(tmp_path), unfinished=UnfinishedTurn("cancelled", pending, "m1", None),
    )
    turns = list_fork_turns(store, parent_sid)
    assert [item.turn_no for item in turns] == [1]
    fork_id = fork_session(store, parent_sid, 1)
    forked = store.load_session(fork_id, include_turns=True)
    assert forked.turn_count == 1 and forked.unfinished is None
    assert store.load_session(parent_sid).unfinished.request == pending
