"""Tests for Stage 1 git worktree isolation management, write guards, and AgentTools hooks."""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from snow_agent.core import agent_worktree as wt_mod
from snow_agent.core.agent_capability_tools import AgentTools
from snow_agent.core.agent_plan import InvalidParams
from snow_agent.core.agent_session_codec import new_session_id
from snow_agent.core.agent_session_schema import initialize_session_schema
from snow_agent.core.agent_session_store import DB_FILENAME, SessionLock
from snow_agent.core.agent_skills import session_primer
from snow_agent.core.agent_worktree import (
    ENTER_WORKTREE_SCHEMA,
    ENTER_WORKTREE_TOOL,
    MAX_ENTER_WORKTREE_REASON_CHARS,
    WORKTREE_ENV_VARS,
    WorktreeContext,
    bind_worktree_owner,
    check_worktree_write_boundary,
    compute_repo_key,
    detect_git_repo,
    ensure_worktree,
    enter_worktree_result,
    find_worktree_by_path,
    generate_worktree_name,
    inspect_worktree,
    is_managed_worktree_path,
    list_worktrees,
    parse_enter_worktree,
    preview_enter_worktree,
    prune_worktrees,
    remove_worktree,
    validate_branch_name,
    validate_worktree_name,
)
from snow_agent.core.errors import SnowError
from snow_agent.core.task_git import _scan_worktrees


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test User")
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    (path / "pkg").mkdir()
    (path / "pkg" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "initial")
    return path.resolve()


# ---- repo detection, naming & validation ----------------------------------------


def test_detect_git_repo_and_repo_key_consistency(tmp_path: Path) -> None:
    non_git = tmp_path / "plain"
    non_git.mkdir()
    with pytest.raises(SnowError) as exc:
        detect_git_repo(non_git)
    assert exc.value.code == "worktree_not_git"

    repo_a = _init_repo(tmp_path / "group-a" / "myrepo")
    repo_b = _init_repo(tmp_path / "group-b" / "myrepo")
    cfg = tmp_path / "cfg"

    id_root = detect_git_repo(repo_a)
    id_sub = detect_git_repo(repo_a / "pkg")
    id_other = detect_git_repo(repo_b)

    assert id_root.repo_root == repo_a
    assert id_root.relative_subpath == ""
    assert id_sub.repo_root == repo_a
    assert id_sub.relative_subpath == "pkg"
    assert id_root.repo_key == id_sub.repo_key
    assert id_root.common_dir == id_sub.common_dir
    assert id_root.repo_key != id_other.repo_key
    assert id_root.repo_key.startswith("myrepo-")

    ensured = ensure_worktree(repo_a, "wt1", config_dir=cfg)
    id_from_wt = detect_git_repo(ensured.context.worktree_path)
    assert id_from_wt.common_dir == id_root.common_dir
    assert id_from_wt.repo_key == id_root.repo_key


@pytest.mark.parametrize(
    "bad_name",
    ["", ".meta", ".hidden", "-leading", "a..b", "a/b", "a\\b", "bad space", "x" * 65],
)
def test_validate_worktree_name_rejects_invalid(bad_name: str) -> None:
    with pytest.raises(SnowError) as exc:
        validate_worktree_name(bad_name)
    assert exc.value.code == "invalid_arguments"


def test_validate_name_branch_and_generator(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    assert validate_worktree_name("feat-1.2_ok") == "feat-1.2_ok"
    generated = generate_worktree_name()
    assert generated.startswith("wt-")
    assert len(generated) == 9
    assert validate_worktree_name(generated) == generated

    assert validate_branch_name(repo, "snow/wt/feat-1") == "snow/wt/feat-1"
    for bad in ("", "-bad", "snow/wt/a..b", "snow/wt/bad@{1}"):
        with pytest.raises(SnowError) as exc:
            validate_branch_name(repo, bad)
        assert exc.value.code == "invalid_arguments"


# ---- path isolation & subdirectory preservation ---------------------------------


def test_path_isolation_and_task_git_non_interference(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    cfg = tmp_path / "cfg"

    ensured = ensure_worktree(repo, "iso-1", config_dir=cfg)
    wt_path = ensured.context.worktree_path

    assert ensured.created is True
    assert ensured.dirty_origin is False
    assert ensured.subpath_fallback is False
    assert ensured.effective_cwd == wt_path
    assert ".git" not in wt_path.parts
    assert wt_path.parent.parent == (cfg / "worktrees").resolve()
    assert (wt_path.parent / ".meta" / "iso-1.json").is_file()
    assert not (wt_path / ".meta").exists()

    # Origin repo stays clean and task_git._scan_worktrees does not see a nested repo.
    assert _git(repo, "status", "--porcelain") == ""
    assert _scan_worktrees(repo) == [repo]

    # Glob and Grep work inside the worktree (no .git segment suppression).
    tools = AgentTools(ensured.effective_cwd, config_dir=cfg, worktree=ensured.context)
    glob_res = tools.execute("Glob", {"pattern": "**/*.py"})
    assert glob_res["ok"] is True
    assert glob_res["data"]["paths"] == ["pkg/app.py"]

    grep_res = tools.execute("Grep", {"pattern": "VALUE"})
    assert grep_res["ok"] is True
    assert grep_res["data"]["matches"][0]["path"] == "pkg/app.py"

    assert is_managed_worktree_path(wt_path, config_dir=cfg) is True
    assert is_managed_worktree_path(wt_path / "pkg", config_dir=cfg) is True
    assert is_managed_worktree_path(repo, config_dir=cfg) is False
    found = find_worktree_by_path(wt_path / "pkg", config_dir=cfg)
    assert found is not None and found.name == "iso-1"
    assert find_worktree_by_path(repo, config_dir=cfg) is None


def test_subpath_preservation_and_fallback(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    cfg = tmp_path / "cfg"

    # Existing tracked subdir is preserved in the worktree.
    ensured_sub = ensure_worktree(repo / "pkg", "sub-keep", config_dir=cfg)
    assert ensured_sub.subpath_fallback is False
    assert ensured_sub.effective_cwd == ensured_sub.context.worktree_path / "pkg"
    assert ensured_sub.meta.relative_subpath == "pkg"

    # Untracked subdir does not exist in HEAD -> falls back to worktree root.
    untracked_dir = repo / "local_only" / "nested"
    untracked_dir.mkdir(parents=True)
    ensured_fb = ensure_worktree(untracked_dir, "sub-fb", config_dir=cfg)
    assert ensured_fb.subpath_fallback is True
    assert ensured_fb.effective_cwd == ensured_fb.context.worktree_path
    assert ensured_fb.meta.relative_subpath == "local_only/nested"


# ---- attach, conflicts, dirty origin & rollback ---------------------------------


def test_ensure_attach_conflicts_dirty_origin_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "repo")
    cfg = tmp_path / "cfg"

    # Make a second commit so we have two distinct refs.
    first_commit = _git(repo, "rev-parse", "HEAD")
    (repo / "README.md").write_text("v2\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "second")
    second_commit = _git(repo, "rev-parse", "HEAD")

    # Dirty origin should be flagged and not copied into worktree.
    (repo / "README.md").write_text("dirty-uncommitted\n", encoding="utf-8")

    # must_exist fails when absent.
    with pytest.raises(SnowError) as missing_exc:
        ensure_worktree(repo, "feat-a", config_dir=cfg, must_exist=True)
    assert missing_exc.value.code == "worktree_not_found"

    created = ensure_worktree(repo, "feat-a", base_ref=first_commit, config_dir=cfg)
    assert created.created is True
    assert created.dirty_origin is True
    assert (created.context.worktree_path / "README.md").read_text(encoding="utf-8") == "hello\n"

    # Re-ensure without base_ref attaches cleanly.
    attached = ensure_worktree(repo, "feat-a", config_dir=cfg, must_exist=True)
    assert attached.created is False
    assert attached.context.worktree_path == created.context.worktree_path

    # Re-ensure with conflicting base_ref raises worktree_conflict.
    with pytest.raises(SnowError) as conflict_exc:
        ensure_worktree(repo, "feat-a", base_ref=second_commit, config_dir=cfg)
    assert conflict_exc.value.code == "worktree_conflict"

    # Pre-existing unused branch refuses silent reuse.
    _git(repo, "branch", "snow/wt/preexisting")
    with pytest.raises(SnowError) as br_exc:
        ensure_worktree(repo, "preexisting", config_dir=cfg)
    assert br_exc.value.code == "worktree_branch_exists"

    # Branch already checked out elsewhere raises worktree_branch_in_use.
    with pytest.raises(SnowError) as in_use_exc:
        ensure_worktree(repo, "alias-name", branch="snow/wt/feat-a", config_dir=cfg)
    assert in_use_exc.value.code == "worktree_branch_in_use"

    # Rollback cleans directory, branch and metadata if post-add step fails.
    def _boom(*_args, **_kwargs):
        raise OSError("simulated disk error")

    monkeypatch.setattr(wt_mod, "_write_meta_atomic", _boom)
    with pytest.raises(OSError, match="simulated disk error"):
        ensure_worktree(repo, "will-rollback", config_dir=cfg)
    repo_key = compute_repo_key(detect_git_repo(repo).common_dir)
    assert not (cfg / "worktrees" / repo_key / "will-rollback").exists()
    assert not (cfg / "worktrees" / repo_key / ".meta" / "will-rollback.json").exists()
    branches = _git(repo, "branch", "--list", "snow/wt/will-rollback")
    assert branches == ""


# ---- symlink rejection ----------------------------------------------------------


def test_symlink_safety_checks(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    repo_key = detect_git_repo(repo).repo_key
    real_dir = tmp_path / "external"
    real_dir.mkdir()

    # 1. Symlinked worktrees root
    cfg1 = tmp_path / "cfg1"
    cfg1.mkdir()
    (cfg1 / "worktrees").symlink_to(real_dir)
    with pytest.raises(SnowError) as exc1:
        ensure_worktree(repo, "wt", config_dir=cfg1)
    assert exc1.value.code == "worktree_invalid_path"

    # 2. Symlinked repo bucket
    cfg2 = tmp_path / "cfg2"
    (cfg2 / "worktrees").mkdir(parents=True)
    (cfg2 / "worktrees" / repo_key).symlink_to(real_dir)
    with pytest.raises(SnowError) as exc2:
        ensure_worktree(repo, "wt", config_dir=cfg2)
    assert exc2.value.code == "worktree_invalid_path"

    # 3. Symlinked target worktree path
    cfg3 = tmp_path / "cfg3"
    (cfg3 / "worktrees" / repo_key).mkdir(parents=True)
    (cfg3 / "worktrees" / repo_key / "wt").symlink_to(real_dir)
    with pytest.raises(SnowError) as exc3:
        ensure_worktree(repo, "wt", config_dir=cfg3)
    assert exc3.value.code == "worktree_invalid_path"

    # 4. Symlinked .meta directory
    cfg4 = tmp_path / "cfg4"
    (cfg4 / "worktrees" / repo_key).mkdir(parents=True)
    (cfg4 / "worktrees" / repo_key / ".meta").symlink_to(real_dir)
    with pytest.raises(SnowError) as exc4:
        ensure_worktree(repo, "wt", config_dir=cfg4)
    assert exc4.value.code == "worktree_invalid_path"


# ---- .worktreeinclude bounded copy ----------------------------------------------


def test_worktreeinclude_copy_security_and_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "repo")
    cfg = tmp_path / "cfg"

    (repo / ".gitignore").write_text(
        ".env\n*.local\nsecrets/\nignored_big.bin\noutside_link.local\n",
        encoding="utf-8",
    )
    (repo / ".worktreeinclude").write_text(
        "# include ignored local env and secrets\n"
        ".env\n"
        "*.local\n"
        "secrets/\n"
        "!secrets/skip.txt\n"
        "ignored_big.bin\n"
        "not_ignored.txt\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".gitignore", ".worktreeinclude")
    _git(repo, "commit", "-m", "add ignore and worktreeinclude")

    # Ignored files to copy
    (repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (repo / "secrets").mkdir()
    (repo / "secrets" / "api.key").write_text("key-data\n", encoding="utf-8")
    (repo / "secrets" / "skip.txt").write_text("do-not-copy\n", encoding="utf-8")

    # Non-ignored untracked file must NOT be copied even though listed in .worktreeinclude
    (repo / "not_ignored.txt").write_text("untracked-visible\n", encoding="utf-8")

    # Symlink to outside file must be skipped
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("outside\n", encoding="utf-8")
    (repo / "outside_link.local").symlink_to(outside)

    # Oversized ignored file must be skipped under MAX_INCLUDE_FILE_BYTES
    (repo / "ignored_big.bin").write_bytes(b"x" * 256)
    monkeypatch.setattr(wt_mod, "MAX_INCLUDE_FILE_BYTES", 64)

    ensured = ensure_worktree(repo, "inc-test", config_dir=cfg)
    wt_path = ensured.context.worktree_path

    assert ".env" in ensured.copied_includes
    assert "secrets/api.key" in ensured.copied_includes
    assert (wt_path / ".env").read_text(encoding="utf-8") == "SECRET=1\n"
    assert (wt_path / "secrets" / "api.key").read_text(encoding="utf-8") == "key-data\n"
    assert not (wt_path / "secrets" / "skip.txt").exists()
    assert not (wt_path / "not_ignored.txt").exists()
    assert not (wt_path / "outside_link.local").exists()
    assert not (wt_path / "ignored_big.bin").exists()
    assert any("ignored_big.bin" in item for item in ensured.skipped_includes)
    assert any("outside_link.local" in item for item in ensured.skipped_includes)

    # File count cap protection
    monkeypatch.setattr(wt_mod, "MAX_INCLUDE_FILES", 1)
    ensured_cap = ensure_worktree(repo, "inc-cap", config_dir=cfg)
    assert len(ensured_cap.copied_includes) == 1
    assert any("file count limit" in item for item in ensured_cap.skipped_includes)

    # Re-attaching never re-copies .worktreeinclude
    (wt_path / ".env").unlink()
    reattached = ensure_worktree(repo, "inc-test", config_dir=cfg)
    assert reattached.created is False
    assert reattached.copied_includes == ()
    assert not (wt_path / ".env").exists()


# ---- write boundary guard -------------------------------------------------------


def test_write_boundary_blocks_origin_and_sibling_allows_active_and_tmp(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    cfg = tmp_path / "cfg"

    wt1 = ensure_worktree(repo, "wt-one", config_dir=cfg)
    wt2 = ensure_worktree(repo, "wt-two", config_dir=cfg)

    tools = AgentTools(wt1.effective_cwd, config_dir=cfg, worktree=wt1.context)

    # Write & Edit inside active worktree succeed.
    res_write = tools.execute("Write", {"file_path": "pkg/new.py", "content": "X = 1\n"})
    assert res_write["ok"] is True
    res_edit = tools.execute(
        "Edit", {"file_path": "pkg/app.py", "old_string": "VALUE = 1", "new_string": "VALUE = 2"}
    )
    assert res_edit["ok"] is True

    # Write & Edit targeting origin repo are blocked.
    origin_file = repo / "pkg" / "app.py"
    res_origin_write = tools.execute(
        "Write", {"file_path": str(origin_file), "content": "HACK = 1\n"}
    )
    assert res_origin_write["ok"] is False
    assert res_origin_write["error"]["code"] == "worktree_origin_write_blocked"
    assert origin_file.read_text(encoding="utf-8") == "VALUE = 1\n"

    res_origin_edit = tools.execute(
        "Edit",
        {"file_path": str(origin_file), "old_string": "VALUE = 1", "new_string": "VALUE = 9"},
    )
    assert res_origin_edit["ok"] is False
    assert res_origin_edit["error"]["code"] == "worktree_origin_write_blocked"

    # Write targeting sibling linked worktree is blocked.
    sibling_file = wt2.context.worktree_path / "pkg" / "app.py"
    res_sib = tools.execute(
        "Write", {"file_path": str(sibling_file), "content": "SIB = 1\n"}
    )
    assert res_sib["ok"] is False
    assert res_sib["error"]["code"] == "worktree_origin_write_blocked"
    assert sibling_file.read_text(encoding="utf-8") == "VALUE = 1\n"

    # Read / Glob / Grep on origin and sibling remain allowed.
    res_read_origin = tools.execute("Read", {"file_path": str(origin_file)})
    assert res_read_origin["ok"] is True
    res_read_sib = tools.execute("Read", {"file_path": str(sibling_file)})
    assert res_read_sib["ok"] is True

    # Writes outside repo (e.g. scratch/tmp or config dir outside worktrees) are allowed.
    scratch_file = tmp_path / "scratch.txt"
    res_scratch = tools.execute("Write", {"file_path": str(scratch_file), "content": "ok\n"})
    assert res_scratch["ok"] is True
    cfg_note = cfg / "notes.txt"
    res_cfg = tools.execute("Write", {"file_path": str(cfg_note), "content": "note\n"})
    assert res_cfg["ok"] is True

    # Direct helper check
    assert check_worktree_write_boundary(wt1.context.worktree_path / "a", wt1.context) is None
    assert check_worktree_write_boundary(origin_file, None) is None


# ---- inspect, list, remove, active lock protection & prune ----------------------


def test_remove_protects_dirty_ahead_and_active_session_lock(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    cfg = tmp_path / "cfg"

    wt_clean = ensure_worktree(repo, "clean-wt", config_dir=cfg)
    wt_dirty = ensure_worktree(repo, "dirty-wt", config_dir=cfg)
    wt_ahead = ensure_worktree(repo, "ahead-wt", config_dir=cfg)
    wt_locked = ensure_worktree(repo, "locked-wt", config_dir=cfg)

    listed = list_worktrees(repo, config_dir=cfg)
    assert [item.meta.name for item in listed] == [
        "ahead-wt",
        "clean-wt",
        "dirty-wt",
        "locked-wt",
    ]

    # 1. Clean removal with delete_branch=True succeeds.
    removed_clean = remove_worktree(repo, "clean-wt", delete_branch=True, config_dir=cfg)
    assert removed_clean["removed"] is True
    assert removed_clean["branch_deleted"] is True
    assert not wt_clean.context.worktree_path.exists()
    assert _git(repo, "branch", "--list", "snow/wt/clean-wt") == ""

    # 2. Dirty worktree blocked without --force, removed with --force.
    (wt_dirty.context.worktree_path / "untracked.txt").write_text("wip\n", encoding="utf-8")
    st_dirty = inspect_worktree(wt_dirty.meta, config_dir=cfg)
    assert st_dirty.dirty is True
    assert "untracked.txt" in st_dirty.changed_files
    with pytest.raises(SnowError) as dirty_exc:
        remove_worktree(repo, "dirty-wt", config_dir=cfg)
    assert dirty_exc.value.code == "worktree_has_changes"
    removed_dirty = remove_worktree(repo, "dirty-wt", force=True, config_dir=cfg)
    assert removed_dirty["removed"] is True
    assert removed_dirty["branch_deleted"] is False
    assert _git(repo, "branch", "--list", "snow/wt/dirty-wt") != ""

    # 3. Ahead commits blocked without --force, removed with --force + delete_branch.
    (wt_ahead.context.worktree_path / "README.md").write_text("committed\n", encoding="utf-8")
    _git(wt_ahead.context.worktree_path, "add", "README.md")
    _git(wt_ahead.context.worktree_path, "commit", "-m", "ahead commit")
    st_ahead = inspect_worktree(wt_ahead.meta, config_dir=cfg)
    assert st_ahead.dirty is False
    assert st_ahead.ahead_commits == 1
    with pytest.raises(SnowError) as ahead_exc:
        remove_worktree(repo, "ahead-wt", config_dir=cfg)
    assert ahead_exc.value.code == "worktree_has_changes"
    removed_ahead = remove_worktree(
        repo, "ahead-wt", force=True, delete_branch=True, config_dir=cfg
    )
    assert removed_ahead["branch_deleted"] is True
    assert _git(repo, "branch", "--list", "snow/wt/ahead-wt") == ""

    # 4. Active session lock blocks removal EVEN WITH force=True (via SQLite sessions.cwd).
    session_id = new_session_id()
    db_path = cfg / DB_FILENAME
    conn = sqlite3.connect(db_path)
    initialize_session_schema(conn, db_path)
    conn.execute(
        "INSERT INTO sessions (session_id, seq, cwd, model_id, turn_count, message_count,"
        " created_at, updated_at) VALUES (?, 1, ?, 'm', 1, 2, '2026-01-01T00:00:00Z',"
        " '2026-01-01T00:00:00Z')",
        (session_id, str(wt_locked.context.worktree_path / "pkg")),
    )
    conn.commit()
    conn.close()

    lock = SessionLock(session_id, base_dir=cfg).acquire(mode="chat")
    try:
        st_locked = inspect_worktree(wt_locked.meta, config_dir=cfg)
        assert st_locked.active_session_ids == (session_id,)
        with pytest.raises(SnowError) as locked_exc:
            remove_worktree(repo, "locked-wt", force=True, delete_branch=True, config_dir=cfg)
        assert locked_exc.value.code == "worktree_in_use"
    finally:
        lock.release()

    # Also test lock detection via metadata owner_id before SQLite persistence.
    owner_sid = new_session_id()
    bind_worktree_owner(wt_locked.meta, owner_sid, config_dir=cfg)
    owner_lock = SessionLock(owner_sid, base_dir=cfg).acquire(mode="chat")
    try:
        with pytest.raises(SnowError) as owner_exc:
            remove_worktree(repo, "locked-wt", force=True, config_dir=cfg)
        assert owner_exc.value.code == "worktree_in_use"
    finally:
        owner_lock.release()

    # Once unlocked, removal succeeds.
    assert remove_worktree(repo, "locked-wt", delete_branch=True, config_dir=cfg)["removed"] is True


def test_prune_worktrees_cleans_orphaned_metadata(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    cfg = tmp_path / "cfg"

    live = ensure_worktree(repo, "live-wt", config_dir=cfg)
    stale = ensure_worktree(repo, "stale-wt", config_dir=cfg)
    shutil.rmtree(stale.context.worktree_path)

    res = prune_worktrees(repo, config_dir=cfg)
    assert res["pruned"] == ["stale-wt"]
    assert res["count"] == 1
    assert [item.meta.name for item in list_worktrees(repo, config_dir=cfg)] == ["live-wt"]
    assert live.context.worktree_path.is_dir()


# ---- AgentTools primer, Bash env vars & rebind_workspace ------------------------


def test_agent_tools_default_primer_rebind_and_bash_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path / "repo")
    cfg = tmp_path / "cfg"

    # Even if parent env has stale SNOW_WORKTREE_*, default worktree=None clears them.
    monkeypatch.setenv("SNOW_WORKTREE_NAME", "stale-env")
    tools = AgentTools(repo, config_dir=cfg)
    assert tools.worktree is None
    assert tools.primer() == session_primer(tools.list_skills(), tools.root)

    env_probe = (
        "printf '%s|%s|%s|%s|%s' "
        "\"$PWD\" \"$SNOW_WORKTREE_NAME\" \"$SNOW_WORKTREE_PATH\" "
        "\"$SNOW_WORKTREE_BRANCH\" \"$SNOW_WORKTREE_ORIGIN\""
    )
    bash_default = tools.execute("Bash", {"command": env_probe})
    assert bash_default["ok"] is True
    assert bash_default["data"]["stdout"] == f"{repo}||||"

    # Track object identities and background subscriber across rebind_workspace.
    original_interaction = tools.interaction
    original_bg = tools.background
    events: list[tuple[str, object]] = []
    unsub = original_bg.subscribe(lambda kind, info: events.append((kind, info)))
    tools.set_turn_token("turn-42")

    ensured = ensure_worktree(repo, "rebind-wt", config_dir=cfg)

    # Failed rebind leaves state untouched.
    with pytest.raises(SnowError) as bad_rebind:
        tools.rebind_workspace(tmp_path / "does-not-exist", worktree=ensured.context)
    assert bad_rebind.value.code == "invalid_workspace"
    assert tools.root == repo
    assert tools.worktree is None

    # Rebind into managed worktree.
    new_root = tools.rebind_workspace(ensured.effective_cwd, worktree=ensured.context)
    assert new_root == ensured.effective_cwd
    assert tools.root == ensured.effective_cwd
    assert tools.worktree == ensured.context
    assert tools.project.root == ensured.effective_cwd
    assert tools.interaction is original_interaction
    assert tools.background is original_bg

    # Primer includes structured worktree section right after Workspace line.
    primer = tools.primer()
    lines = primer.splitlines()
    assert lines[0] == f"Workspace: {ensured.effective_cwd}"
    assert lines[1] == ""
    assert lines[2] == "Worktree (isolated):"
    assert f"- Name: {ensured.context.name}" in primer
    assert f"- Branch: {ensured.context.branch}" in primer
    assert f"- Worktree root: {ensured.context.worktree_path}" in primer
    assert f"- Origin workspace: {ensured.context.origin_repo_root}" in primer
    assert "Edit files inside this worktree; do not edit the origin checkout." in primer
    # Skills still appear after the worktree section.
    if "Skills available:" in primer:
        assert primer.index("Worktree (isolated):") < primer.index("Skills available:")

    # Bash runs in worktree cwd with SNOW_WORKTREE_* env vars set.
    bash_wt = tools.execute("Bash", {"command": env_probe})
    assert bash_wt["ok"] is True
    assert bash_wt["data"]["stdout"] == (
        f"{ensured.effective_cwd}|{ensured.context.name}|{ensured.context.worktree_path}"
        f"|{ensured.context.branch}|{ensured.context.origin_repo_root}"
    )

    # Write guard is active after rebind; subagent inherits it by default.
    assert tools.execute(
        "Write", {"file_path": str(repo / "blocked.txt"), "content": "no"}
    )["error"]["code"] == "worktree_origin_write_blocked"
    sub = tools.for_subagent(frozenset({"Write", "Read"}))
    assert sub.worktree == ensured.context
    assert sub.execute(
        "Write", {"file_path": str(repo / "blocked2.txt"), "content": "no"}
    )["error"]["code"] == "worktree_origin_write_blocked"

    # Rebind back to origin (exit worktree): clears primer, env vars, and write guard.
    tools.rebind_workspace(repo, worktree=None)
    assert tools.root == repo
    assert tools.worktree is None
    assert "Worktree (isolated):" not in tools.primer()
    assert tools.primer() == session_primer(tools.list_skills(), tools.root)
    bash_exit = tools.execute("Bash", {"command": env_probe})
    assert bash_exit["data"]["stdout"] == f"{repo}||||"
    after_exit = tools.execute("Write", {"file_path": "ok_after_exit.txt", "content": "yes"})
    assert after_exit["ok"] is True
    unsub()


# ---- WorktreeContext serialization & EnterWorktree codec ------------------------


def test_worktree_context_serialization_roundtrip(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    cfg = tmp_path / "cfg"
    ctx = ensure_worktree(repo, "ser-wt", config_dir=cfg).context

    restored = WorktreeContext.from_dict(ctx.to_dict())
    assert restored == ctx
    assert set(ctx.env_vars()) == set(WORKTREE_ENV_VARS)

    with pytest.raises(ValueError):
        WorktreeContext.from_dict({"name": "only"})


def test_enter_worktree_schema_parser_preview_and_result(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    cfg = tmp_path / "cfg"

    assert ENTER_WORKTREE_SCHEMA["name"] == ENTER_WORKTREE_TOOL
    assert ENTER_WORKTREE_SCHEMA["parameters"]["required"] == ["reason"]
    assert ENTER_WORKTREE_SCHEMA["parameters"]["additionalProperties"] is False

    parsed_min = parse_enter_worktree({"reason": "User asked for an isolated branch."})
    assert parsed_min.name is None
    assert parsed_min.base_ref is None
    assert parsed_min.reason == "User asked for an isolated branch."

    parsed_full = parse_enter_worktree(
        {"name": "feat-x", "reason": "Isolate refactor", "base_ref": "main"}
    )
    assert parsed_full.name == "feat-x"
    assert parsed_full.base_ref == "main"

    for bad in (
        "not-a-dict",
        {},
        {"reason": "   "},
        {"reason": "a" * (MAX_ENTER_WORKTREE_REASON_CHARS + 1)},
        {"reason": "ok", "extra": 1},
        {"reason": "ok", "name": "bad/name"},
        {"reason": "ok", "base_ref": "-HEAD"},
    ):
        with pytest.raises(InvalidParams):
            parse_enter_worktree(bad)

    # Preview is strictly read-only and detects dirty origin.
    (repo / "README.md").write_text("dirty\n", encoding="utf-8")
    preview = preview_enter_worktree(repo, name="preview-wt", config_dir=cfg)
    assert preview["name"] == "preview-wt"
    assert preview["branch"] == "snow/wt/preview-wt"
    assert preview["dirty_origin"] is True
    assert preview["attaching"] is False
    assert not Path(preview["worktree_path"]).exists()

    # Result codec covers approved, rejected, cancelled and failure.
    approved = enter_worktree_result({"approved": True, "worktree": preview})
    assert approved["ok"] is True
    assert approved["data"]["approved"] is True
    assert approved["data"]["status"] == "entered"
    assert "Uncommitted changes" in approved["data"]["note"]

    rejected = enter_worktree_result({"approved": False, "status": "rejected"})
    assert rejected["ok"] is True
    assert rejected["data"]["approved"] is False
    assert rejected["data"]["status"] == "rejected"

    cancelled = enter_worktree_result(None)
    assert cancelled["ok"] is True
    assert cancelled["data"]["status"] == "cancelled"

    failed = enter_worktree_result(
        {"approved": False, "error_code": "worktree_conflict", "error": "Branch conflict"}
    )
    assert failed["ok"] is False
    assert failed["error"]["code"] == "worktree_conflict"

    failed_dict = enter_worktree_result(
        {"approved": False, "error": {"code": "worktree_not_git", "message": "Not git"}}
    )
    assert failed_dict["ok"] is False
    assert failed_dict["error"] == {"code": "worktree_not_git", "message": "Not git"}


# ---- verifier regression & edge-case tests --------------------------------------


def test_exited_session_allows_remove_and_bind_owner_none(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    cfg = tmp_path / "cfg"

    # Case 1: Persisted session enters wt, binds owner_id, then exits back to repo
    # while still holding its SessionLock. sessions.cwd is authoritative -> remove allowed.
    wt1 = ensure_worktree(repo, "exited-wt", config_dir=cfg)
    sid1 = new_session_id()
    bind_worktree_owner(wt1.meta, sid1, config_dir=cfg)

    db_path = cfg / DB_FILENAME
    conn = sqlite3.connect(db_path)
    initialize_session_schema(conn, db_path)
    conn.execute(
        "INSERT INTO sessions (session_id, seq, cwd, model_id, turn_count, message_count,"
        " created_at, updated_at) VALUES (?, 1, ?, 'm', 1, 2, '2026-01-01T00:00:00Z',"
        " '2026-01-01T00:00:00Z')",
        (sid1, str(wt1.context.worktree_path)),
    )
    conn.commit()

    lock1 = SessionLock(sid1, base_dir=cfg).acquire(mode="chat")
    try:
        # While cwd is inside wt1, removal is blocked.
        with pytest.raises(SnowError) as exc_in:
            remove_worktree(repo, "exited-wt", force=True, config_dir=cfg)
        assert exc_in.value.code == "worktree_in_use"

        # Simulate `/worktree exit`: update sessions.cwd back to origin repo while lock stays held.
        conn.execute("UPDATE sessions SET cwd = ? WHERE session_id = ?", (str(repo), sid1))
        conn.commit()
        assert inspect_worktree(wt1.meta, config_dir=cfg).active_session_ids == ()
        res = remove_worktree(repo, "exited-wt", delete_branch=True, config_dir=cfg)
        assert res["removed"] is True
    finally:
        conn.close()
        lock1.release()

    # Case 2: Unpersisted turn-0 session bound via owner_id cleared by bind_worktree_owner(None).
    wt2 = ensure_worktree(repo, "turn0-wt", config_dir=cfg)
    sid2 = new_session_id()
    meta2 = bind_worktree_owner(wt2.meta, sid2, config_dir=cfg)
    lock2 = SessionLock(sid2, base_dir=cfg).acquire(mode="chat")
    try:
        with pytest.raises(SnowError) as exc_turn0:
            remove_worktree(repo, "turn0-wt", force=True, config_dir=cfg)
        assert exc_turn0.value.code == "worktree_in_use"

        cleared = bind_worktree_owner(meta2, None, config_dir=cfg)
        assert cleared.owner_id is None
        assert inspect_worktree(cleared, config_dir=cfg).active_session_ids == ()
        assert remove_worktree(repo, "turn0-wt", delete_branch=True, config_dir=cfg)["removed"]
    finally:
        lock2.release()


def test_detached_head_on_managed_worktree_raises_conflict(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    cfg = tmp_path / "cfg"

    wt = ensure_worktree(repo, "detach-wt", config_dir=cfg)
    _git(wt.context.worktree_path, "checkout", "--detach", "HEAD")

    with pytest.raises(SnowError) as exc:
        ensure_worktree(repo, "detach-wt", config_dir=cfg)
    assert exc.value.code == "worktree_conflict"
    assert "detached HEAD" in exc.value.message


def test_worktreeinclude_bracket_brace_patterns_and_parent_file_collision(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    cfg = tmp_path / "cfg"

    # Older commit where `secrets` is a tracked regular file.
    (repo / "secrets").write_text("tracked-regular-file\n", encoding="utf-8")
    _git(repo, "add", "secrets")
    _git(repo, "commit", "-m", "secrets as file")
    older_commit = _git(repo, "rev-parse", "HEAD")

    # Later commit replaces `secrets` file with ignored dir + adds bracket/brace include rules.
    _git(repo, "rm", "secrets")
    (repo / ".gitignore").write_text("secrets/\nbuild-1/\nenv-a/\n", encoding="utf-8")
    (repo / ".worktreeinclude").write_text(
        "secrets/api.key\nbuild-[0-9]/cfg.json\n{env-a,env-b}/*.local\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".gitignore", ".worktreeinclude")
    _git(repo, "commit", "-m", "replace secrets with ignored dir")

    (repo / "secrets").mkdir()
    (repo / "secrets" / "api.key").write_text("k\n", encoding="utf-8")
    (repo / "build-1").mkdir()
    (repo / "build-1" / "cfg.json").write_text("{}\n", encoding="utf-8")
    (repo / "env-a").mkdir()
    (repo / "env-a" / "dev.local").write_text("A=1\n", encoding="utf-8")

    # Creating from older_commit where `secrets` is a regular file must NOT abort/rollback:
    # it skips secrets/api.key cleanly while copying bracket & brace matches.
    ensured = ensure_worktree(repo, "compat-wt", base_ref=older_commit, config_dir=cfg)
    wt_path = ensured.context.worktree_path
    assert (wt_path / "secrets").is_file()
    assert "build-1/cfg.json" in ensured.copied_includes
    assert "env-a/dev.local" in ensured.copied_includes
    assert (wt_path / "build-1" / "cfg.json").read_text(encoding="utf-8") == "{}\n"
    assert (wt_path / "env-a" / "dev.local").read_text(encoding="utf-8") == "A=1\n"
    assert any("secrets/api.key" in item for item in ensured.skipped_includes)


def test_write_boundary_blocks_symlink_escape_and_nonexistent_origin_nested(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path / "repo")
    cfg = tmp_path / "cfg"
    wt = ensure_worktree(repo, "sym-guard", config_dir=cfg)
    tools = AgentTools(wt.effective_cwd, config_dir=cfg, worktree=wt.context)

    # File symlink inside active worktree pointing back into origin repo.
    (wt.context.worktree_path / "link_to_origin_file.py").symlink_to(repo / "pkg" / "app.py")
    res_file_link = tools.execute(
        "Write", {"file_path": "link_to_origin_file.py", "content": "HACK\n"}
    )
    assert res_file_link["ok"] is False
    assert res_file_link["error"]["code"] == "worktree_origin_write_blocked"
    assert (repo / "pkg" / "app.py").read_text(encoding="utf-8") == "VALUE = 1\n"

    # Directory symlink inside active worktree pointing back to origin repo dir.
    (wt.context.worktree_path / "link_to_origin_dir").symlink_to(repo / "pkg")
    res_dir_link = tools.execute(
        "Write", {"file_path": "link_to_origin_dir/escaped.py", "content": "HACK\n"}
    )
    assert res_dir_link["ok"] is False
    assert res_dir_link["error"]["code"] == "worktree_origin_write_blocked"
    assert not (repo / "pkg" / "escaped.py").exists()

    # Non-existent nested path inside origin repo must also be blocked before mkdir.
    missing_nested = repo / "missing" / "nested" / "file.py"
    res_nested = tools.execute(
        "Write", {"file_path": str(missing_nested), "content": "NOPE\n"}
    )
    assert res_nested["ok"] is False
    assert res_nested["error"]["code"] == "worktree_origin_write_blocked"
    assert not (repo / "missing").exists()


def test_rebind_workspace_reloads_project_skills(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    cfg = tmp_path / "cfg"

    wt = ensure_worktree(repo, "skill-wt", config_dir=cfg)
    skill_dir = wt.context.worktree_path / ".agents" / "skills" / "wt-only-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: wt-only-skill\ndescription: Skill only in worktree.\n---\nBody.\n",
        encoding="utf-8",
    )

    tools = AgentTools(repo, config_dir=cfg)
    assert tools.list_skills().find("wt-only-skill") is None
    assert "wt-only-skill" not in tools.primer()

    tools.rebind_workspace(wt.effective_cwd, worktree=wt.context)
    assert tools.list_skills().find("wt-only-skill") is not None
    assert "wt-only-skill" in tools.primer()

    tools.rebind_workspace(repo, worktree=None)
    assert tools.list_skills().find("wt-only-skill") is None
    assert "wt-only-skill" not in tools.primer()

