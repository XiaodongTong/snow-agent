"""CLI, service and TUI exit-CWD tests for built-in agent worktree isolation."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from snow_agent.cli.app import run_cli
from snow_agent.core import agent_loop
from snow_agent.core.agent_session_store import SessionLock
from snow_agent.core.agent_worktree import ensure_worktree, worktrees_root_dir
from snow_agent.core.model_adapter import AssistantDone, StreamDone
from snow_agent.core.model_adapter import TextDelta as AdapterTextDelta
from snow_agent.core.model_adapter import ToolCall as AdapterToolCall
from snow_agent.entrypoints import tui

KEY_MARKER = "SNOW-WT-CLI-KEY-MARKER-42"

MODELS_YAML = """\
default_model: gpt-wt-test
models:
  - id: gpt-wt-test
    provider: openai
    protocol: openai
    base_url: https://api.example.com/v1
    model: gpt-wt-test
    api_key_file: k.env
"""


def cli(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = run_cli(list(args))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def json_out(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, dict[str, Any]]:
    code, out, _ = cli(capsys, *args)
    return code, json.loads(out)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _commit(repo: Path, rel: str, content: str, message: str) -> str:
    target = repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(repo, "add", rel)
    _git(
        repo,
        "-c", "user.name=Snow Test",
        "-c", "user.email=snow@example.com",
        "commit", "-q", "-m", message,
    )
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def env_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("SNOW_AGENT_NOTIFY", "0")

    llm_dir = tmp_path / "llm"
    llm_dir.mkdir(parents=True, exist_ok=True)
    (llm_dir / "k.env").write_text(KEY_MARKER + "\n", encoding="utf-8")
    models_yaml = llm_dir / "models.yaml"
    models_yaml.write_text(MODELS_YAML, encoding="utf-8")

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _commit(repo, "README.md", "# hello\n", "initial commit")
    return repo, models_yaml, config_dir


class WriteOnceAdapter:
    """Scripted model adapter: first request writes a file, second answers."""

    def __init__(
        self,
        entry: Any,
        *,
        rel_path: str = "wt_note.txt",
        content: str = "written inside session\n",
        reply: str = "all done",
    ) -> None:
        self.entry = entry
        self.rel_path = rel_path
        self.content = content
        self.reply = reply
        self.calls = 0
        self.histories: list[list[Any]] = []

    def user_message(self, text: str) -> dict[str, Any]:
        return {"role": "user", "content": text}

    def tool_results_message(self, calls: Any, results: Any) -> list[dict[str, Any]]:
        return [
            {
                "role": "tool",
                "tool_call_id": call.call_id,
                "content": json.dumps(result),
            }
            for call, result in zip(calls, results, strict=True)
        ]

    def stream(
        self, history: Any, tools: Any, api_key: str, *, thinking: Any = None
    ) -> Any:
        del tools, api_key, thinking
        self.calls += 1
        self.histories.append(list(history))
        return self._respond(self.calls)

    async def _respond(self, call_no: int) -> Any:
        if call_no == 1 and self.rel_path:
            args = {"path": self.rel_path, "content": self.content}
            yield AdapterToolCall(call_id="c1", name="Write", arguments=args)
            yield AssistantDone(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {
                                "name": "Write",
                                "arguments": json.dumps(args),
                            },
                        }
                    ],
                }
            )
            yield StreamDone()
            return
        yield AdapterTextDelta(self.reply)
        yield AssistantDone({"role": "assistant", "content": self.reply})
        yield StreamDone()


# ---- help & lazy import tests --------------------------------------------------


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


# ---- argument conflict validation ----------------------------------------------


def test_run_rejects_worktree_flag_conflicts(
    capsys: pytest.CaptureFixture[str],
    env_setup: tuple[Path, Path, Path],
) -> None:
    repo, models_yaml, _ = env_setup

    code, payload = json_out(
        capsys,
        "agent", "run",
        "--config", str(models_yaml),
        "--cwd", str(repo),
        "--worktree-base", "main",
        "hello", "--json",
    )
    assert code == 1
    assert payload["error"]["code"] == "invalid_arguments"

    code, payload = json_out(
        capsys,
        "agent", "run",
        "--config", str(models_yaml),
        "--cwd", str(repo),
        "--worktree", "feat",
        "--session", "s-0123456789abcdef",
        "hello", "--json",
    )
    assert code == 1
    assert payload["error"]["code"] == "invalid_arguments"

    code, payload = json_out(
        capsys,
        "agent", "run", "--goal",
        "--config", str(models_yaml),
        "--cwd", str(repo),
        "--worktree-base", "main",
        "achieve goal", "--json",
    )
    assert code == 1
    assert payload["error"]["code"] == "invalid_arguments"

    code, payload = json_out(
        capsys,
        "agent", "run", "--goal",
        "--config", str(models_yaml),
        "--cwd", str(repo),
        "--worktree", "feat",
        "--session", "s-0123456789abcdef",
        "achieve goal", "--json",
    )
    assert code == 1
    assert payload["error"]["code"] == "invalid_arguments"


def test_tui_launch_rejects_worktree_flag_conflicts(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    env_setup: tuple[Path, Path, Path],
) -> None:
    repo, models_yaml, _ = env_setup
    monkeypatch.setattr(tui, "_terminal_is_interactive", lambda: True)

    code = tui.launch(
        [],
        config_path=str(models_yaml),
        cwd=str(repo),
        worktree_base="main",
    )
    captured = capsys.readouterr()
    assert code == 1
    assert "invalid_arguments" in captured.err

    code = tui.launch(
        [],
        config_path=str(models_yaml),
        cwd=str(repo),
        worktree="feat",
        session_id="s-0123456789abcdef",
    )
    captured = capsys.readouterr()
    assert code == 1
    assert "invalid_arguments" in captured.err


# ---- agent run (default zero-change & --worktree) ------------------------------


def test_agent_run_default_without_worktree_unchanged(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    env_setup: tuple[Path, Path, Path],
) -> None:
    repo, models_yaml, config_dir = env_setup
    monkeypatch.setattr(
        agent_loop,
        "build_adapter",
        lambda entry, *_a: WriteOnceAdapter(entry, rel_path="direct.txt", reply="direct ok"),
    )

    code, payload = json_out(
        capsys,
        "agent", "run",
        "--config", str(models_yaml),
        "--cwd", str(repo),
        "write direct.txt", "--json",
    )
    assert code == 0
    assert payload["ok"] is True
    assert "worktree" not in payload
    assert (repo / "direct.txt").is_file()
    assert not worktrees_root_dir(config_dir).exists()

    monkeypatch.setattr(
        agent_loop,
        "build_adapter",
        lambda entry, *_a: WriteOnceAdapter(entry, rel_path="", reply="plain text ok"),
    )
    code, out, _ = cli(
        capsys,
        "agent", "run",
        "--config", str(models_yaml),
        "--cwd", str(repo),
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
    first_commit = _git(repo, "rev-parse", "HEAD")
    _commit(repo, "second.txt", "second\n", "second commit")
    # Dirty origin checkout should not be copied into the new worktree.
    (repo / "origin_dirty.txt").write_text("untracked origin\n", encoding="utf-8")

    monkeypatch.setattr(
        agent_loop,
        "build_adapter",
        lambda entry, *_a: WriteOnceAdapter(entry, rel_path="isolated.txt", reply="isolated ok"),
    )

    code, payload = json_out(
        capsys,
        "agent", "run",
        "--config", str(models_yaml),
        "--cwd", str(repo),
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
    monkeypatch.setattr(
        agent_loop,
        "build_adapter",
        lambda entry, *_a: WriteOnceAdapter(entry, rel_path="", reply="text reply"),
    )
    code, out, _ = cli(
        capsys,
        "agent", "run",
        "--config", str(models_yaml),
        "--cwd", str(repo),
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
        capsys,
        "agent", "run",
        "--config", str(models_yaml),
        "--cwd", str(repo),
        "--worktree", "missing-wt",
        "--continue",
        "resume please", "--json",
    )
    assert code == 1
    assert payload["error"]["code"] == "worktree_not_found"

    # First run creates worktree and saves turn 1.
    adapters: list[WriteOnceAdapter] = []

    def make_adapter(entry: Any, *_args: Any) -> WriteOnceAdapter:
        adapter = WriteOnceAdapter(entry, rel_path="", reply=f"turn-{len(adapters) + 1}")
        adapters.append(adapter)
        return adapter

    monkeypatch.setattr(agent_loop, "build_adapter", make_adapter)
    code, first = json_out(
        capsys,
        "agent", "run",
        "--config", str(models_yaml),
        "--cwd", str(repo),
        "--worktree", "cont-wt",
        "first message", "--json",
    )
    assert code == 0
    first_sid = first["session_id"]

    # Second run with --worktree cont-wt --continue resumes the exact same session.
    code, second = json_out(
        capsys,
        "agent", "run",
        "--config", str(models_yaml),
        "--cwd", str(repo),
        "--worktree", "cont-wt",
        "--continue",
        "second message", "--json",
    )
    assert code == 0
    assert second["session_id"] == first_sid
    assert second["worktree"]["name"] == "cont-wt"
    # Second request history should include the prior turn (longer than turn 1's).
    assert len(adapters[1].histories[0]) > len(adapters[0].histories[0])


def test_agent_run_goal_with_worktree_json_and_text(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    env_setup: tuple[Path, Path, Path],
) -> None:
    repo, models_yaml, _ = env_setup
    monkeypatch.setattr(
        agent_loop,
        "build_adapter",
        lambda entry, *_a: WriteOnceAdapter(
            entry, rel_path="goal_done.txt", reply="goal complete"
        ),
    )

    code, payload = json_out(
        capsys,
        "agent", "run", "--goal",
        "--no-review",
        "--check", "test -f goal_done.txt",
        "--config", str(models_yaml),
        "--cwd", str(repo),
        "--worktree", "goal-wt",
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
    monkeypatch.setattr(
        agent_loop,
        "build_adapter",
        lambda entry, *_a: WriteOnceAdapter(entry, rel_path="", reply="goal text complete"),
    )
    code, out, _ = cli(
        capsys,
        "agent", "run", "--goal",
        "--no-review",
        "--check", "test -f goal_done.txt",
        "--config", str(models_yaml),
        "--cwd", str(repo),
        "--worktree", "goal-wt",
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
        capsys,
        "agent", "run",
        "--config", str(models_yaml),
        "--cwd", str(non_git),
        "--worktree", "nope",
        "hello", "--json",
    )
    assert code == 1
    assert payload["error"]["code"] == "worktree_not_git"


# ---- snow agent worktree list | remove | prune ---------------------------------


def test_agent_worktree_list_remove_and_prune(
    capsys: pytest.CaptureFixture[str],
    env_setup: tuple[Path, Path, Path],
) -> None:
    repo, _, config_dir = env_setup

    # Empty list (text & JSON).
    code, out, _ = cli(capsys, "agent", "worktree", "list", "--cwd", str(repo))
    assert code == 0 and "No managed worktrees found" in out
    code, payload = json_out(
        capsys, "agent", "worktree", "list", "--cwd", str(repo), "--json"
    )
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
    code, payload = json_out(
        capsys, "agent", "worktree", "list", "--cwd", str(repo), "--json"
    )
    assert code == 0 and payload["count"] == 2
    by_name = {item["name"]: item for item in payload["worktrees"]}
    assert by_name["wt-clean"]["dirty"] is False
    assert by_name["wt-dirty"]["dirty"] is True
    assert by_name["wt-dirty"]["ahead_commits"] == 1

    # Active session lock protects wt-dirty even with --force.
    lock = SessionLock("s-1111222233334444", base_dir=config_dir).acquire(mode="chat")
    try:
        code, listed = json_out(
            capsys, "agent", "worktree", "list", "--cwd", str(repo), "--json"
        )
        assert code == 0
        dirty_row = next(item for item in listed["worktrees"] if item["name"] == "wt-dirty")
        assert dirty_row["active"] is True
        assert "s-1111222233334444" in dirty_row["active_session_ids"]

        code, err_payload = json_out(
            capsys,
            "agent", "worktree", "remove", "wt-dirty",
            "--cwd", str(repo), "--force", "--json",
        )
        assert code == 1
        assert err_payload["error"]["code"] == "worktree_in_use"
    finally:
        lock.release()

    # Dirty / ahead worktree refuses removal without --force.
    code, err_payload = json_out(
        capsys,
        "agent", "worktree", "remove", "wt-dirty",
        "--cwd", str(repo), "--json",
    )
    assert code == 1
    assert err_payload["error"]["code"] == "worktree_has_changes"

    # --force removes wt-dirty while keeping branch by default.
    code, rm_payload = json_out(
        capsys,
        "agent", "worktree", "remove", "wt-dirty",
        "--cwd", str(repo), "--force", "--json",
    )
    assert code == 0
    assert rm_payload["removed"] is True
    assert rm_payload["branch_deleted"] is False
    assert not ensured_dirty.effective_cwd.exists()
    assert _git(repo, "branch", "--list", "snow/wt/wt-dirty")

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
    assert not _git(repo, "branch", "--list", "snow/wt/wt-clean")

    # Prune when nothing is stale.
    code, out, _ = cli(capsys, "agent", "worktree", "prune", "--cwd", str(repo))
    assert code == 0 and "No stale worktree metadata found." in out

    # Create an orphaned worktree (manually deleted dir) and prune it.
    ensured_orphan = ensure_worktree(repo, "wt-orphan", config_dir=config_dir)
    shutil.rmtree(ensured_orphan.effective_cwd)
    code, prune_payload = json_out(
        capsys, "agent", "worktree", "prune", "--cwd", str(repo), "--json"
    )
    assert code == 0
    assert prune_payload["count"] == 1
    assert prune_payload["pruned"] == ["wt-orphan"]


# ---- TUI exit-CWD protection ---------------------------------------------------


def test_tui_exit_cwd_protection(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    env_setup: tuple[Path, Path, Path],
) -> None:
    repo_a, models_yaml, config_dir = env_setup
    repo_b = tmp_path / "repo_b"
    repo_b.mkdir()
    _git(repo_b, "init", "-q", "-b", "main")
    _commit(repo_b, "README.md", "# b\n", "init b")

    monkeypatch.setattr(tui, "_terminal_is_interactive", lambda: True)
    follow_calls: list[tuple[Path, Path]] = []

    def fake_follow(started: Path, final: Path) -> bool:
        follow_calls.append((started, final))
        return True

    from snow_agent.core import exit_cwd

    monkeypatch.setattr(exit_cwd, "follow_exit_cwd", fake_follow)

    class StubRuntime:
        def __init__(self, spec: Any) -> None:
            self.cwd = Path(spec.cwd).resolve()
            self.worktree = spec.worktree
            self.closed = False

        def close_sync(self) -> None:
            self.closed = True

    active_stub: list[StubRuntime] = []
    next_app_hook: list[Any] = [None]

    from snow_agent.core import agent_runtime

    def fake_open(spec: Any) -> StubRuntime:
        stub = StubRuntime(spec)
        active_stub.append(stub)
        return stub

    monkeypatch.setattr(agent_runtime.AgentRuntime, "open", staticmethod(fake_open))

    class StubApp:
        return_code = 0

        def __init__(self, *, runtime: Any) -> None:
            self.runtime = runtime

        def run(self, **kwargs: Any) -> None:
            del kwargs
            if next_app_hook[0] is not None:
                next_app_hook[0](self.runtime)

    from snow_agent.entrypoints.agent_tui import chat_app

    monkeypatch.setattr(chat_app, "AgentTuiApp", StubApp)

    # 1. Start with --worktree and exit still inside the worktree: MUST NOT inject cd.
    follow_calls.clear()
    next_app_hook[0] = None
    rc = tui.launch(
        [], config_path=str(models_yaml), cwd=str(repo_a), worktree="tui-wt"
    )
    assert rc == 0
    assert active_stub[-1].closed is True
    assert active_stub[-1].worktree is not None
    assert follow_calls == []

    # 2. Even if runtime.worktree were None, a final_cwd inside managed worktrees MUST NOT inject.
    follow_calls.clear()
    managed_wt = ensure_worktree(repo_a, "tui-wt-2", config_dir=config_dir)

    def move_to_managed(rt: StubRuntime) -> None:
        rt.cwd = managed_wt.effective_cwd
        rt.worktree = None

    next_app_hook[0] = move_to_managed
    rc = tui.launch([], config_path=str(models_yaml), cwd=str(repo_a))
    assert rc == 0
    assert follow_calls == []

    # 3. Deleted final_cwd MUST NOT inject cd.
    follow_calls.clear()
    vanished = tmp_path / "vanished_dir"
    vanished.mkdir()

    def move_and_delete(rt: StubRuntime) -> None:
        rt.cwd = vanished
        rt.worktree = None
        vanished.rmdir()

    next_app_hook[0] = move_and_delete
    rc = tui.launch([], config_path=str(models_yaml), cwd=str(repo_a))
    assert rc == 0
    assert follow_calls == []

    # 4. Started in repo_a with --worktree, switched via /project to real repo_b: MUST inject cd.
    follow_calls.clear()

    def switch_project(rt: StubRuntime) -> None:
        rt.cwd = repo_b.resolve()
        rt.worktree = None

    next_app_hook[0] = switch_project
    rc = tui.launch(
        [], config_path=str(models_yaml), cwd=str(repo_a), worktree="tui-wt"
    )
    assert rc == 0
    assert follow_calls == [(repo_a.resolve(), repo_b.resolve())]

    # 5. Normal start in repo_a, exit in repo_a: no cd needed.
    follow_calls.clear()
    next_app_hook[0] = None
    rc = tui.launch([], config_path=str(models_yaml), cwd=str(repo_a))
    assert rc == 0
    assert follow_calls == []
