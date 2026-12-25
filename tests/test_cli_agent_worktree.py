"""CLI, service and TUI exit-CWD tests for built-in agent worktree isolation."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from _agent_worktree import calls, git, init_repo, script_model, write_models_yaml
from snow_agent.cli.app import run_cli
from snow_agent.core.agent_session_store import SessionLock
from snow_agent.core.agent_worktree import ensure_worktree, worktrees_root_dir
from snow_agent.entrypoints import tui


def cli(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = run_cli(list(args))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def json_out(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, dict[str, Any]]:
    code, out, _ = cli(capsys, *args)
    return code, json.loads(out)


def _commit(repo: Path, rel: str, content: str, message: str) -> str:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    git(repo, "add", rel)
    git(repo, "commit", "-qm", message)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def env_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("SNOW_AGENT_NOTIFY", "0")

    return init_repo(tmp_path / "repo"), write_models_yaml(tmp_path), config_dir


def _run_args(repo: Path, config: Path, *options: str) -> tuple[str, ...]:
    return "agent", "run", "--config", str(config), "--cwd", str(repo), *options


def _write_then_reply(monkeypatch: pytest.MonkeyPatch, path: str, reply: str) -> None:
    args = {"path": path, "content": "written inside session\n"}
    script_model(monkeypatch, calls(("c1", "Write", args)), reply)


@pytest.mark.parametrize(
    "argv",
    [
        ["agent", "worktree", "--help"],
        ["agent", "worktree", "list", "--help", "--json"],
        ["agent", "worktree", "remove", "--help", "--json"],
        ["agent", "worktree", "prune", "--help", "--json"],
        ["agent", "chat", "--help"],
        ["agent", "run", "--help"],
    ],
)
def test_worktree_help_keeps_textual_and_sdks_unloaded(argv: list[str]) -> None:
    code = """
import json, sys
from snow_agent.entrypoints.cli import main
assert main(json.loads(sys.argv[1])) == 0
assert not {
    name for name in sys.modules
    if name.split(".")[0] in {"textual", "openai", "anthropic", "httpx2"}
    or name.startswith("snow_agent.entrypoints.agent_tui")
}
"""
    proc = subprocess.run(
        [sys.executable, "-c", code, json.dumps(argv)],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    if "--json" in argv:
        payload = json.loads(proc.stdout)
        assert isinstance(payload, dict)
    else:
        assert "USAGE" in proc.stdout


def test_agent_help_exposes_worktree_subcommand_and_flags(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, out, _ = cli(capsys, "agent", "--help")
    assert code == 0 and "worktree" in out

    for sub in ("chat", "run"):
        code, out, _ = cli(capsys, "agent", sub, "--help")
        assert code == 0
        assert "--worktree" in out
        assert "--worktree-base" in out


def test_run_rejects_worktree_flag_conflicts(
    capsys: pytest.CaptureFixture[str],
    env_setup: tuple[Path, Path, Path],
) -> None:
    repo, models_yaml, _ = env_setup

    for mode in ((), ("--goal",)):
        for flags in (
            ("--worktree-base", "main"), ("--worktree", "feat", "--session", "s-0123456789abcdef"),
        ):
            args = _run_args(repo, models_yaml, *mode, *flags)
            code, payload = json_out(capsys, *args, "hello", "--json")
            assert code == 1
            assert payload["error"]["code"] == "invalid_arguments"


def test_tui_launch_rejects_worktree_flag_conflicts(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    env_setup: tuple[Path, Path, Path],
) -> None:
    repo, models_yaml, _ = env_setup
    monkeypatch.setattr(tui, "_terminal_is_interactive", lambda: True)

    for kwargs in (
        {"worktree_base": "main"}, {"worktree": "feat", "session_id": "s-0123456789abcdef"},
    ):
        code = tui.launch([], config_path=str(models_yaml), cwd=str(repo), **kwargs)
        assert code == 1
        assert "invalid_arguments" in capsys.readouterr().err


def test_agent_run_default_without_worktree_unchanged(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    env_setup: tuple[Path, Path, Path],
) -> None:
    repo, models_yaml, config_dir = env_setup
    _write_then_reply(monkeypatch, "direct.txt", "direct ok")

    code, payload = json_out(
        capsys, *_run_args(repo, models_yaml),
        "write direct.txt", "--json",
    )
    assert code == 0
    assert payload["ok"] is True
    assert "worktree" not in payload
    assert (repo / "direct.txt").is_file()
    assert not worktrees_root_dir(config_dir).exists()

    script_model(monkeypatch, "plain text ok")
    code, out, _ = cli(
        capsys, *_run_args(repo, models_yaml),
        "say hi",
    )
    assert code == 0
    assert "plain text ok" in out
    assert "worktree:" not in out


def test_agent_run_with_worktree_json_text_and_base_ref(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    env_setup: tuple[Path, Path, Path],
) -> None:
    repo, models_yaml, config_dir = env_setup
    first_commit = git(repo, "rev-parse", "HEAD")
    _commit(repo, "second.txt", "second\n", "second commit")
    # Dirty origin checkout should not be copied into the new worktree.
    (repo / "origin_dirty.txt").write_text("untracked origin\n", encoding="utf-8")

    _write_then_reply(monkeypatch, "isolated.txt", "isolated ok")

    code, payload = json_out(
        capsys, *_run_args(repo, models_yaml),
        "--worktree", "feat-alpha",
        "--worktree-base", first_commit,
        "write isolated.txt", "--json",
    )
    assert code == 0
    assert payload["ok"] is True
    wt = payload["worktree"]
    assert wt["name"] == "feat-alpha"
    assert wt["branch"] == "snow/wt/feat-alpha"
    assert wt["origin_repo_root"] == str(repo.resolve())
    assert wt["base_commit"] == first_commit
    assert wt["dirty"] is True
    assert wt["ahead_commits"] == 0
    assert wt["dirty_origin"] is True

    wt_path = Path(wt["path"])
    assert wt_path.is_dir()
    assert (wt_path / "isolated.txt").is_file()
    assert not (wt_path / "second.txt").exists()
    assert not (wt_path / "origin_dirty.txt").exists()
    assert not (repo / "isolated.txt").exists()

    # Text mode attaches to the same worktree and prints concise footer + cleanup hint.
    script_model(monkeypatch, "text reply")
    code, out, _ = cli(
        capsys, *_run_args(repo, models_yaml),
        "--worktree", "feat-alpha",
        "check status",
    )
    assert code == 0
    assert "text reply" in out
    assert "worktree: feat-alpha (snow/wt/feat-alpha, dirty)" in out
    assert f"path: {wt_path}" in out
    assert "snow agent worktree remove feat-alpha" in out
    assert wt_path.is_dir()
    assert worktrees_root_dir(config_dir).is_dir()


def test_agent_run_worktree_continue_existing_and_missing(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    env_setup: tuple[Path, Path, Path],
) -> None:
    repo, models_yaml, _ = env_setup

    # Missing worktree with --continue must fail with worktree_not_found and create nothing.
    code, payload = json_out(
        capsys, *_run_args(repo, models_yaml),
        "--worktree", "missing-wt",
        "--continue",
        "resume please", "--json",
    )
    assert code == 1
    assert payload["error"]["code"] == "worktree_not_found"

    # First run creates worktree and saves turn 1.
    requests = script_model(monkeypatch, "turn-1", "turn-2")
    code, first = json_out(
        capsys, *_run_args(repo, models_yaml),
        "--worktree", "cont-wt",
        "first message", "--json",
    )
    assert code == 0
    first_sid = first["session_id"]

    # Second run with --worktree cont-wt --continue resumes the exact same session.
    code, second = json_out(
        capsys, *_run_args(repo, models_yaml),
        "--worktree", "cont-wt",
        "--continue",
        "second message", "--json",
    )
    assert code == 0
    assert second["session_id"] == first_sid
    assert second["worktree"]["name"] == "cont-wt"
    # Second request history should include the prior turn (longer than turn 1's).
    assert len(requests[1][0]) > len(requests[0][0])


def test_agent_run_goal_with_worktree_json_and_text(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    env_setup: tuple[Path, Path, Path],
) -> None:
    repo, models_yaml, _ = env_setup
    goal_args = _run_args(
        repo, models_yaml, "--goal", "--no-review", "--check", "test -f goal_done.txt",
        "--worktree", "goal-wt",
    )
    _write_then_reply(monkeypatch, "goal_done.txt", "goal complete")

    code, payload = json_out(
        capsys, *goal_args,
        "create goal_done.txt", "--json",
    )
    assert code == 0
    assert payload["ok"] is True
    assert payload["goal"]["status"] == "achieved"
    wt = payload["worktree"]
    assert wt["name"] == "goal-wt"
    assert wt["branch"] == "snow/wt/goal-wt"
    assert wt["dirty"] is True
    assert (Path(wt["path"]) / "goal_done.txt").is_file()
    assert not (repo / "goal_done.txt").exists()

    # Text output for --goal --worktree also includes the worktree footer.
    script_model(monkeypatch, "goal text complete")
    code, out, _ = cli(
        capsys, *goal_args,
        "verify goal_done.txt",
    )
    assert code == 0
    assert "worktree: goal-wt (snow/wt/goal-wt, dirty)" in out
    assert "snow agent worktree remove goal-wt" in out


def test_agent_run_worktree_in_non_git_dir_fails(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    env_setup: tuple[Path, Path, Path],
) -> None:
    _, models_yaml, _ = env_setup
    non_git = tmp_path / "plain_dir"
    non_git.mkdir()

    code, payload = json_out(
        capsys, *_run_args(non_git, models_yaml),
        "--worktree", "nope",
        "hello", "--json",
    )
    assert code == 1
    assert payload["error"]["code"] == "worktree_not_git"


def test_agent_worktree_list_remove_and_prune(
    capsys: pytest.CaptureFixture[str],
    env_setup: tuple[Path, Path, Path],
) -> None:
    repo, _, config_dir = env_setup

    def manage(*args: str) -> tuple[int, dict[str, Any]]:
        return json_out(capsys, "agent", "worktree", *args, "--cwd", str(repo), "--json")

    # Empty list (text & JSON).
    code, out, _ = cli(capsys, "agent", "worktree", "list", "--cwd", str(repo))
    assert code == 0 and "No managed worktrees found" in out
    code, payload = manage("list")
    assert code == 0
    assert payload["count"] == 0
    assert payload["worktrees"] == []

    # Create two worktrees: one clean, one dirty + ahead commit.
    ensured_clean = ensure_worktree(repo, "wt-clean", config_dir=config_dir)
    ensured_dirty = ensure_worktree(
        repo, "wt-dirty", config_dir=config_dir, owner_id="s-1111222233334444"
    )
    _commit(ensured_dirty.effective_cwd, "committed.txt", "v1\n", "ahead commit")
    (ensured_dirty.effective_cwd / "uncommitted.txt").write_text("wip\n", encoding="utf-8")

    # List text & JSON.
    code, out, _ = cli(capsys, "agent", "worktree", "list", "--cwd", str(repo))
    assert code == 0
    assert "wt-clean" in out and "wt-dirty" in out and "+1 commit(s)" in out
    code, payload = manage("list")
    assert code == 0 and payload["count"] == 2
    by_name = {item["name"]: item for item in payload["worktrees"]}
    assert by_name["wt-clean"]["dirty"] is False
    assert by_name["wt-dirty"]["dirty"] is True
    assert by_name["wt-dirty"]["ahead_commits"] == 1

    # Active session lock protects wt-dirty even with --force.
    with SessionLock("s-1111222233334444", base_dir=config_dir).acquire(mode="chat"):
        code, listed = manage("list")
        assert code == 0
        dirty_row = next(item for item in listed["worktrees"] if item["name"] == "wt-dirty")
        assert dirty_row["active"] is True
        assert "s-1111222233334444" in dirty_row["active_session_ids"]

        code, err_payload = manage("remove", "wt-dirty", "--force")
        assert code == 1
        assert err_payload["error"]["code"] == "worktree_in_use"

    # Dirty / ahead worktree refuses removal without --force.
    code, err_payload = manage("remove", "wt-dirty")
    assert code == 1
    assert err_payload["error"]["code"] == "worktree_has_changes"

    # --force removes wt-dirty while keeping branch by default.
    code, rm_payload = manage("remove", "wt-dirty", "--force")
    assert code == 0
    assert rm_payload["removed"] is True
    assert rm_payload["branch_deleted"] is False
    assert not ensured_dirty.effective_cwd.exists()
    assert git(repo, "branch", "--list", "snow/wt/wt-dirty")

    # Clean worktree removes without --force and deletes branch with --delete-branch.
    code, out, _ = cli(
        capsys,
        "agent", "worktree", "remove", "wt-clean",
        "--cwd", str(repo), "--delete-branch",
    )
    assert code == 0
    assert "Removed worktree 'wt-clean'" in out
    assert "branch deleted: snow/wt/wt-clean" in out
    assert not ensured_clean.effective_cwd.exists()
    assert not git(repo, "branch", "--list", "snow/wt/wt-clean")

    # Prune when nothing is stale.
    code, out, _ = cli(capsys, "agent", "worktree", "prune", "--cwd", str(repo))
    assert code == 0 and "No stale worktree metadata found." in out

    # Create an orphaned worktree (manually deleted dir) and prune it.
    ensured_orphan = ensure_worktree(repo, "wt-orphan", config_dir=config_dir)
    shutil.rmtree(ensured_orphan.effective_cwd)
    code, prune_payload = manage("prune")
    assert code == 0
    assert prune_payload["count"] == 1
    assert prune_payload["pruned"] == ["wt-orphan"]


def test_tui_exit_cwd_protection(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    env_setup: tuple[Path, Path, Path],
) -> None:
    repo_a, models_yaml, config_dir = env_setup
    repo_b = init_repo(tmp_path / "repo_b")
    managed = ensure_worktree(repo_a, "tui-wt-2", config_dir=config_dir)
    vanished = tmp_path / "vanished_dir"
    vanished.mkdir()

    from unittest.mock import Mock

    from snow_agent.core import agent_runtime, exit_cwd
    from snow_agent.entrypoints.agent_tui import chat_app

    follow = Mock(return_value=True)
    monkeypatch.setattr(tui, "_terminal_is_interactive", lambda: True)
    monkeypatch.setattr(exit_cwd, "follow_exit_cwd", follow)

    def open_runtime(spec: Any) -> Mock:
        return Mock(cwd=Path(spec.cwd).resolve(), worktree=spec.worktree)

    monkeypatch.setattr(agent_runtime.AgentRuntime, "open", staticmethod(open_runtime))

    class StubApp:
        return_code = 0

        def __init__(self, *, runtime: Any) -> None:
            self.runtime = runtime

        def run(self, **kwargs: Any) -> None:
            if destination is not None:
                self.runtime.cwd = destination
                self.runtime.worktree = None
            if destination == vanished:
                vanished.rmdir()
            runtimes.append(self.runtime)

    runtimes: list[Any] = []
    monkeypatch.setattr(chat_app, "AgentTuiApp", StubApp)
    for worktree, destination in (
        ("tui-wt", None), (None, managed.effective_cwd), (None, vanished),
        ("tui-wt", repo_b), (None, None),
    ):
        follow.reset_mock()
        rc = tui.launch([], config_path=str(models_yaml), cwd=str(repo_a), worktree=worktree)
        assert rc == 0
        runtimes[-1].close_sync.assert_called_once()
        if worktree and destination is None:
            assert runtimes[-1].worktree is not None
        if destination == repo_b:
            follow.assert_called_once_with(repo_a, repo_b)
        else:
            follow.assert_not_called()
