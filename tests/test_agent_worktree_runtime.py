"""Runtime, loop, and persistence tests for git worktree isolation."""

from __future__ import annotations

import asyncio
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
import yaml

from _agent_worktree import (
    git,
    init_repo,
    runtime,
    script_model,
    submit,
    write_call,
    write_models_yaml,
)
from snow_agent.core.agent_goal import GoalBudget, GoalCriteria
from snow_agent.core.agent_prompt import DEFAULT_SYSTEM_PROMPT
from snow_agent.core.agent_runtime import (
    RuntimeEvent,
    WorktreeChanged,
)
from snow_agent.core.agent_session_codec import new_session_id
from snow_agent.core.agent_session_schema import (
    SESSION_SCHEMA_VERSION,
    initialize_session_schema,
    read_schema_version,
)
from snow_agent.core.agent_session_store import DB_FILENAME, SessionStore, is_session_locked
from snow_agent.core.agent_sessions import open_or_resume_session, session_to_public_dict
from snow_agent.core.agent_workspace_changes import TurnChanges, WorkspaceObserver
from snow_agent.core.agent_worktree import ensure_worktree, remove_worktree
from snow_agent.core.errors import SnowError
from snow_agent.core.model_messages import TextPart


def test_schema_v6_to_v7_upgrade_is_idempotent_and_preserves_rows(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True)
    db_path = cfg_dir / DB_FILENAME

    legacy_sid = new_session_id()
    # Construct a v6 database without sessions.worktree_json.
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        f"""
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO meta(key, value) VALUES ('schema_version', '6'), ('seq_counter', '1');
        CREATE TABLE sessions (
            session_id TEXT PRIMARY KEY,
            seq INTEGER NOT NULL UNIQUE,
            cwd TEXT NOT NULL,
            model_id TEXT NOT NULL,
            thinking_json TEXT,
            title TEXT,
            summary TEXT,
            turn_count INTEGER NOT NULL DEFAULT 0,
            message_count INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        INSERT INTO sessions VALUES (
            '{legacy_sid}', 1, '/tmp/old', 'm1', NULL, 'Old', 'Done',
            0, 0, '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00'
        );
        """
    )
    conn.commit()
    conn.close()

    store = SessionStore(cfg_dir)
    c1 = store.connect()
    try:
        initialize_session_schema(c1, db_path)
        assert read_schema_version(c1) == SESSION_SCHEMA_VERSION == 7
        cols = {row["name"] for row in c1.execute("PRAGMA table_info(sessions)")}
        assert "worktree_json" in cols
        # Running a second time is idempotent.
        initialize_session_schema(c1, db_path)
        assert read_schema_version(c1) == 7
    finally:
        c1.close()

    # Backup file created for v6 -> v7 upgrade and legacy row preserved with worktree=None.
    backups = list(cfg_dir.glob(f"{DB_FILENAME}.v6-backup-*"))
    assert len(backups) == 1
    meta = store.get_session_meta(legacy_sid)
    assert meta is not None
    assert meta.worktree is None
    assert "worktree" not in session_to_public_dict(meta)


def test_worktree_session_persist_resume_and_missing_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path / "repo")
    cfg_dir = tmp_path / "cfg"
    models_yaml = write_models_yaml(tmp_path)
    store = SessionStore(cfg_dir)

    ensured = ensure_worktree(repo, "persist-wt", config_dir=cfg_dir)

    # First run inside the worktree.
    script_model(monkeypatch, "done in worktree")

    with runtime(
        models_yaml, store, ensured.effective_cwd, interactive=False, worktree=ensured.context
    ) as rt1:
        assert rt1.worktree == ensured.context
        assert rt1.snapshot().worktree == ensured.context
        sid = rt1.session_id
        assert sid is not None
        # Even before turn 1 commits, a worktree session holds its lock.
        assert is_session_locked(sid, base_dir=cfg_dir) is True

        outcome = asyncio.run(submit(rt1, "hello in wt"))
        assert outcome.ok is True
        assert outcome.reply == "done in worktree"

    # Stored metadata carries worktree_json and exposes it in public dict.
    rec = store.get_session_meta(sid)
    assert rec is not None and rec.worktree is not None
    assert rec.worktree["name"] == "persist-wt"
    assert session_to_public_dict(rec)["worktree"]["branch"] == "snow/wt/persist-wt"

    # Resume via --session ID (without passing worktree): restores WorktreeContext, primer, guard.
    requests2 = script_model(
        monkeypatch,
        write_call("c1", str(repo / "app.py"), "BLOCKED\n"),
        "write was blocked",
    )

    with runtime(models_yaml, store, interactive=False, session_id=sid) as rt2:
        assert rt2.worktree == ensured.context
        assert rt2.cwd == ensured.effective_cwd
        assert rt2.snapshot().worktree == ensured.context

        assert asyncio.run(submit(rt2, "try editing origin")).ok is True
        # Dynamic primer (message 1) includes worktree section while system message stays static.
        history, _ = requests2[0]
        sys_msg, primer_msg = history[0].parts[0], history[1].parts[0]
        assert isinstance(sys_msg, TextPart) and isinstance(primer_msg, TextPart)
        assert "Worktree (isolated):" not in sys_msg.text
        assert "Worktree (isolated):" in primer_msg.text
        assert (repo / "app.py").read_text(encoding="utf-8") == "VALUE = 1\n"

    # Resume via --continue in worktree cwd also restores WorktreeContext.
    with runtime(
        models_yaml, store, ensured.effective_cwd, interactive=False, continue_latest=True
    ) as rt3:
        assert rt3.session_id == sid
        assert rt3.worktree == ensured.context

    # Delete worktree dir externally -> resuming via --session raises worktree_missing.
    shutil.rmtree(ensured.context.worktree_path)
    with pytest.raises(SnowError) as missing_exc:
        with runtime(models_yaml, store, interactive=False, session_id=sid):
            pytest.fail("resumed an invalid worktree")
    assert missing_exc.value.code == "worktree_missing"
    assert missing_exc.value.details["name"] == "persist-wt"
    assert missing_exc.value.details["branch"] == "snow/wt/persist-wt"
    assert missing_exc.value.details["origin_repo_root"] == str(repo)


def test_inplace_enter_and_exit_worktree_preserves_history_and_refreshes_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path / "repo")
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(cfg_dir))
    models_yaml = write_models_yaml(tmp_path)
    store = SessionStore(cfg_dir)

    rules_yaml = cfg_dir / "rules.yaml"
    rules = [{"id": "origin_rule", "path": str(repo), "prompt": "ORIGIN_RULE_TOKEN"}]
    rules_yaml.write_text(yaml.safe_dump({"rules": rules}), encoding="utf-8")

    requests = script_model(
        monkeypatch,
        "turn 1 in origin",
        write_call("c_wt", "wt_file.txt", "from wt\n"),
        "turn 2 in wt",
        "turn 3 back in origin",
    )

    with runtime(models_yaml, store, repo) as rt:
        events: list[RuntimeEvent] = []
        rt.subscribe(events.append)
        sid = rt.session_id
        assert sid is not None
        assert rt.worktree is None
        # Default normal session does not lock before first turn.
        assert is_session_locked(sid, base_dir=cfg_dir) is False

        async def _scenario() -> None:
            # Turn 1 in origin.
            out1 = await submit(rt, "first message in origin")
            assert out1.ok is True and out1.reply == "turn 1 in origin"

            # Enter worktree in-place.
            ensured = rt.enter_worktree("feat-live")
            assert rt.session_id == sid
            assert rt.cwd == ensured.effective_cwd
            assert rt.worktree == ensured.context
            assert rt.snapshot().worktree == ensured.context

            # Add a worktree-scoped chat rule in rules.yaml to verify rule_loader rebinding.
            rules.append({
                "id": "wt_rule", "path": str(ensured.effective_cwd),
                "prompt": "WORKTREE_RULE_TOKEN",
            })
            rules_yaml.write_text(yaml.safe_dump({"rules": rules}), encoding="utf-8")

            entered_evts = [e for e in events if isinstance(e, WorktreeChanged)]
            assert len(entered_evts) == 1
            assert entered_evts[0].action == "entered"
            assert entered_evts[0].previous_cwd == repo
            assert entered_evts[0].cwd == ensured.effective_cwd
            assert entered_evts[0].worktree == ensured.context

            # SQLite updated to worktree cwd & worktree_json; active lock blocks removal.
            rec_in = store.get_session_meta(sid)
            assert rec_in is not None
            assert rec_in.cwd == str(ensured.effective_cwd)
            assert rec_in.worktree is not None and rec_in.worktree["name"] == "feat-live"
            with pytest.raises(SnowError) as lock_exc:
                remove_worktree(repo, "feat-live", force=True, config_dir=cfg_dir)
            assert lock_exc.value.code == "worktree_in_use"

            # Turn 2 inside worktree sees turn 1 history + refreshed worktree primer & rule.
            out2 = await submit(rt, "second message in wt")
            assert out2.ok is True and out2.reply == "turn 2 in wt"
            assert any(f["path"] == "wt_file.txt" for f in out2.files)
            assert (ensured.context.worktree_path / "wt_file.txt").is_file()
            assert not (repo / "wt_file.txt").exists()

            turn2_msgs = requests[1][0]
            primer_text = "".join(
                p.text for p in turn2_msgs[1].parts if isinstance(p, TextPart)
            )
            assert "Worktree (isolated):" in primer_text
            assert "WORKTREE_RULE_TOKEN" in primer_text
            assert "ORIGIN_RULE_TOKEN" not in primer_text
            user_texts = [
                p.text for m in turn2_msgs[2:] if m.role == "user"
                for p in m.parts if isinstance(p, TextPart)
            ]
            assert any("first message in origin" in t for t in user_texts)

            # Exit worktree back to origin (remove=False).
            exit_res = rt.exit_worktree(remove=False)
            assert exit_res["exited"] is True
            assert exit_res["removed"] is False
            assert rt.session_id == sid
            assert rt.cwd == repo
            assert rt.worktree is None
            assert rt.snapshot().worktree is None

            wt_evts = [e for e in events if isinstance(e, WorktreeChanged)]
            assert len(wt_evts) == 2 and wt_evts[1].action == "exited"
            assert wt_evts[1].worktree is None and wt_evts[1].cwd == repo

            # SQLite updated back to origin; removal with --force now succeeds even while open.
            rec_out = store.get_session_meta(sid)
            assert rec_out is not None
            assert rec_out.cwd == str(repo)
            assert rec_out.worktree is None
            assert remove_worktree(
                repo, "feat-live", force=True, delete_branch=True, config_dir=cfg_dir
            )["removed"]

            # Turn 3 back in origin has no worktree primer and still has full history.
            out3 = await submit(rt, "third message back in origin")
            assert out3.ok is True
            turn3_primer = "".join(
                p.text for p in requests[-1][0][1].parts if isinstance(p, TextPart)
            )
            assert "Worktree (isolated):" not in turn3_primer
            assert "ORIGIN_RULE_TOKEN" in turn3_primer
            assert "WORKTREE_RULE_TOKEN" not in turn3_primer

        asyncio.run(_scenario())


def test_exit_worktree_remove_clean_dirty_and_ahead(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    cfg_dir = tmp_path / "cfg"
    models_yaml = write_models_yaml(tmp_path)
    store = SessionStore(cfg_dir)

    with runtime(models_yaml, store, repo) as rt:
        # 1. Clean worktree -> removed and branch deleted.
        wt_clean = rt.enter_worktree("rm-clean")
        res_clean = rt.exit_worktree(remove=True)
        assert res_clean["removed"] is True
        assert res_clean["branch_deleted"] is True
        assert res_clean["kept_reason"] is None
        assert not wt_clean.context.worktree_path.exists()
        assert git(repo, "branch", "--list", "snow/wt/rm-clean") == ""

        # 2. Dirty worktree -> kept with reason.
        wt_dirty = rt.enter_worktree("rm-dirty")
        (wt_dirty.context.worktree_path / "dirty.txt").write_text("wip\n", encoding="utf-8")
        res_dirty = rt.exit_worktree(remove=True)
        assert res_dirty["removed"] is False
        assert res_dirty["kept_reason"] and "uncommitted changes" in res_dirty["kept_reason"]
        assert wt_dirty.context.worktree_path.is_dir()

        # 3. Ahead commits -> kept with reason.
        wt_ahead = rt.enter_worktree("rm-ahead")
        (wt_ahead.context.worktree_path / "README.md").write_text("v2\n", encoding="utf-8")
        git(wt_ahead.context.worktree_path, "add", "README.md")
        git(wt_ahead.context.worktree_path, "commit", "-m", "ahead")
        res_ahead = rt.exit_worktree(remove=True)
        assert res_ahead["removed"] is False
        assert res_ahead["kept_reason"] and "1 commit(s) ahead" in res_ahead["kept_reason"]
        assert wt_ahead.context.worktree_path.is_dir()


def test_worktree_preconditions_block_switch(tmp_path: Path) -> None:
    from snow_agent.core.agent_capability_tools import AgentTools

    repo = init_repo(tmp_path / "repo")
    cfg_dir = tmp_path / "cfg"
    models_yaml = write_models_yaml(tmp_path)
    store = SessionStore(cfg_dir)
    tools = AgentTools(repo, config_dir=cfg_dir, model_config_path=models_yaml)

    with closing(tools), runtime(models_yaml, store, repo, tools=tools) as rt:
        # exit_worktree when not in a worktree -> worktree_not_active
        with pytest.raises(SnowError) as exc_inactive:
            rt.exit_worktree()
        assert exc_inactive.value.code == "worktree_not_active"

        # Active/paused Goal blocks enter_worktree.
        async def _check_goal_and_bg() -> None:
            rt.start_goal(
                "keep checking",
                criteria=GoalCriteria(checks=("true",)),
                budget=GoalBudget(max_rounds=1),
            )
            rt.stop()
            await rt.wait_for_completion()
            assert rt.snapshot().goal is not None
            with pytest.raises(SnowError) as exc_goal:
                rt.enter_worktree("blocked-by-goal")
            assert exc_goal.value.code == "worktree_switch_blocked"
            rt.clear_goal()

            ensured = rt.enter_worktree("ok-wt")
            assert rt.worktree == ensured.context

            # Entering another worktree while already isolated -> worktree_conflict.
            with pytest.raises(SnowError) as exc_dup:
                rt.enter_worktree("second-wt")
            assert exc_dup.value.code == "worktree_conflict"

            # Running background Bash command blocks exit_worktree.
            bg_res = tools.execute("Bash", {"command": "sleep 30", "background": True})
            assert bg_res["ok"] is True and bg_res["data"]["backgrounded"] is True
            cmd_id = bg_res["data"]["command_id"]
            try:
                with pytest.raises(SnowError) as exc_bash:
                    rt.exit_worktree()
                assert exc_bash.value.code == "worktree_switch_blocked"
            finally:
                tools.background.stop_command(cmd_id, by_user=True)
                tools.background.terminate_all(reset=True)

            # Running subagent blocks exit_worktree.
            tools.background.start_subagent("sub-running-1")
            try:
                with pytest.raises(SnowError) as exc_sub:
                    rt.exit_worktree()
                assert exc_sub.value.code == "worktree_switch_blocked"
            finally:
                tools.background.finish_subagent(
                    "sub-running-1", "general", "completed", {"ok": True}, deliver=False
                )

            # After clearing background work, exit works cleanly.
            assert rt.exit_worktree(remove=True)["removed"] is True

        asyncio.run(_check_goal_and_bg())



def test_turn_changes_rebind_and_default_prompt(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    cfg_dir = tmp_path / "cfg"
    wt = ensure_worktree(repo, "tc-wt", config_dir=cfg_dir)

    obs1 = WorkspaceObserver(repo)
    changes = TurnChanges(obs1)
    changes.record_write({"path": "early.txt", "change": "created"})

    obs2 = WorkspaceObserver(wt.effective_cwd)
    obs1.close()
    changes.rebind(obs2)

    target = wt.effective_cwd / "later.txt"
    target.write_text("hi\n", encoding="utf-8")
    changes.record_write({"path": "later.txt", "change": "created"})

    found = asyncio.run(changes.refresh(final=True))
    obs2.close()
    assert [item.path for item in found] == ["early.txt", "later.txt"]

    assert DEFAULT_SYSTEM_PROMPT.startswith("You are Snow.")
    assert "Direct coding requests are yours to complete in the current workspace." in (
        DEFAULT_SYSTEM_PROMPT
    )
    assert "EnterWorktree" in DEFAULT_SYSTEM_PROMPT


def test_open_or_resume_default_unchanged_without_worktree(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    cfg_dir = tmp_path / "cfg"
    models_yaml = write_models_yaml(tmp_path)
    from snow_agent.core.agent_models import load_models_config

    opened = open_or_resume_session(
        config=load_models_config(models_yaml),
        model_id=None,
        cwd=str(repo),
        session_id=None,
        continue_latest=False,
        mode="chat",
        store=SessionStore(cfg_dir),
    )
    try:
        assert opened.worktree is None
        assert opened.controller.worktree is None
        assert opened.controller.lock is None
    finally:
        opened.controller.close()


def test_two_unpersisted_sessions_do_not_clobber_worktree_owner_lock(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    cfg_dir = tmp_path / "cfg"
    models_yaml = write_models_yaml(tmp_path)
    store = SessionStore(cfg_dir)
    ensured = ensure_worktree(repo, "shared-wt", config_dir=cfg_dir)

    with (
        runtime(models_yaml, store, ensured.effective_cwd, worktree=ensured.context) as rt1,
        runtime(models_yaml, store, ensured.effective_cwd, worktree=ensured.context) as rt2,
    ):
        # Closing rt1 must not wipe rt2's owner_id -> remove_worktree stays blocked.
        rt1.close_sync()
        with pytest.raises(SnowError) as exc:
            remove_worktree(repo, "shared-wt", force=True, config_dir=cfg_dir)
        assert exc.value.code == "worktree_in_use"
        assert rt2.session_id in exc.value.details["active_session_ids"]

    # Once both are closed, removal succeeds.
    assert remove_worktree(repo, "shared-wt", delete_branch=True, config_dir=cfg_dir)["removed"]


def test_resume_rejects_symlinked_worktree_pointing_to_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path / "repo")
    cfg_dir = tmp_path / "cfg"
    models_yaml = write_models_yaml(tmp_path)
    store = SessionStore(cfg_dir)
    ensured = ensure_worktree(repo, "sym-resume", config_dir=cfg_dir)

    script_model(monkeypatch, "saved in wt")

    with runtime(
        models_yaml, store, ensured.effective_cwd, interactive=False, worktree=ensured.context
    ) as rt:
        sid = rt.session_id
        assert sid is not None

        assert asyncio.run(submit(rt, "hello")).ok is True

    # Replace worktree directory with a symlink pointing back to origin_repo_root.
    shutil.rmtree(ensured.context.worktree_path)
    ensured.context.worktree_path.symlink_to(repo)

    with pytest.raises(SnowError) as exc:
        with runtime(models_yaml, store, interactive=False, session_id=sid):
            pytest.fail("resumed an invalid worktree")
    assert exc.value.code == "worktree_missing"


def test_exit_worktree_remove_reports_missing_metadata(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    cfg_dir = tmp_path / "cfg"
    models_yaml = write_models_yaml(tmp_path)
    store = SessionStore(cfg_dir)

    with runtime(models_yaml, store, repo) as rt:
        ensured = rt.enter_worktree("vanishing-meta")
        meta_file = ensured.context.worktree_path.parent / ".meta" / "vanishing-meta.json"
        meta_file.unlink()
        res = rt.exit_worktree(remove=True)
        assert res["exited"] is True
        assert res["removed"] is False
        assert res["kept_reason"] == "worktree metadata was not found"

