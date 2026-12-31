"""Local checkout discovery, cache and interactive workspace changes."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from threading import Event

import pytest
from rich.cells import cell_len
from rich.text import Text
from textual.widgets import Input, Static

from _agent_tui_harness import last_screen, make_entries, transcript, wait_until
from _platform_checks import assert_private
from snow_agent.core import agent_projects
from snow_agent.core.agent_projects import (
    RepoStatus,
    current_project,
    load_projects,
    parse_repo_status,
    read_repo_status,
)
from snow_agent.core.agent_sessions import open_or_resume_session
from snow_agent.entrypoints.agent_tui.inline_card import PickerList
from snow_agent.entrypoints.agent_tui.project_picker import (
    ProjectPickerScreen,
    render_project_row,
    status_badge,
)
from test_agent_sessions_tui import _session_config, make_persist_app


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(tmp_path / "config"))
    return tmp_path.resolve()


def _repo(root: Path) -> Path:
    root.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "topic", str(root)], check=True)
    return root


def _app(home, workspace):
    entries = make_entries(home)
    opened = open_or_resume_session(
        config=_session_config(entries, home), model_id=None, cwd=str(workspace),
        session_id=None, continue_latest=False, mode="chat",
    )
    return make_persist_app(home, entries, opened.entry, workspace, controller=opened.controller)


def test_discovery_and_cache(home, monkeypatch):
    root = _repo(home / "outer")
    child = _repo(root / "nested")
    worktree = home / "linked"
    worktree.mkdir()
    (worktree / ".git").write_text("gitdir: ../outer/.git\n")
    (root / "loop").symlink_to(home, target_is_directory=True)
    (home / "alias").symlink_to(root, target_is_directory=True)
    _repo(home / "node_modules/ignore")
    (home / "config").mkdir()
    cache = home / "config/projects.json"
    cache.write_text("not JSON")
    assert current_project(child / "src") == child
    assert current_project(worktree) == worktree
    assert current_project(home) is None

    def load(refresh=False):
        return load_projects(root, refresh=refresh, cancelled=Event())[0]

    assert load() == [worktree, child, root]
    assert_private(cache, 0o600)
    another = _repo(home / "another")
    child.rename(root / "renamed")
    with monkeypatch.context() as patch:
        patch.setattr(agent_projects, "scan_projects", lambda *_: pytest.fail("unexpected scan"))
        assert load() == [worktree, root]
        assert another in load_projects(another, refresh=False, cancelled=Event())[0]
    assert load(True) == [another, worktree, root, root / "renamed"]


def _commit(repo: Path, path: str, text: str, message: str) -> None:
    (repo / path).write_text(text)
    subprocess.run(["git", "-C", str(repo), "add", path], check=True)
    subprocess.run(
        [
            "git", "-C", str(repo),
            "-c", "user.email=t@example.com", "-c", "user.name=Test",
            "commit", "-q", "-m", message,
        ],
        check=True,
    )


def test_repo_status_reports_branch_dirty_ahead_and_behind(home):
    origin = _repo(home / "origin")
    _commit(origin, "README", "a\n", "init")
    clone = home / "clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)
    (clone / "README").write_text("b\n")
    (clone / "extra").write_text("x\n")
    dirty = read_repo_status(clone)
    assert dirty == RepoStatus("topic", dirty=2, ahead=0, behind=0)
    (clone / "README").write_text("a\n")
    _commit(clone, "extra", "x\n", "local")
    _commit(origin, "other", "z\n", "remote")
    subprocess.run(["git", "-C", str(clone), "fetch", "-q"], check=True)
    diverged = read_repo_status(clone)
    assert diverged == RepoStatus("topic", dirty=0, ahead=1, behind=1)
    assert read_repo_status(home) is None


def test_parse_repo_status_reads_detached_and_change_lines():
    status = parse_repo_status(
        "# branch.head main\n"
        "# branch.ab +2 -1\n"
        "1 .M N... 100644 100644 100644 a a README\n"
        "? extra\n"
    )
    assert status == RepoStatus("main", dirty=2, ahead=2, behind=1)
    assert parse_repo_status("# branch.head (detached)\n").branch == "HEAD"
    assert parse_repo_status("# branch.ab +nope -0\n").ahead == 0


def test_project_row_keeps_the_name_above_the_path_and_git_status():
    badge = status_badge(RepoStatus("main", dirty=33, ahead=14, behind=0))
    text = render_project_row(
        "soldier_vs_zombie",
        "~/workingspace/game/soldier_vs_zombie",
        badge,
        width=72,
        current=False,
        highlighted=True,
    )
    lines = text.plain.splitlines()
    assert lines[0].startswith("│") and lines[0].endswith("soldier_vs_zombie")
    assert lines[1].startswith("│")
    assert "~" not in lines[0]
    assert "~/workingspace/game/soldier_vs_zombie" in lines[1]
    assert lines[1].rstrip().endswith("main ○ +33 ↑14")
    assert lines[1].index("~/") < lines[1].index("main ○")
    assert cell_len(lines[1]) == 72
    assert set(lines[2].strip()) == {"─"}
    assert cell_len(lines[2]) == 72

    narrow = render_project_row(
        "soldier_vs_zombie",
        "~/workingspace/game/soldier_vs_zombie",
        badge,
        width=28,
        current=True,
        highlighted=False,
    ).plain.splitlines()
    assert narrow[0].strip() == "✓ soldier_vs_zombie"
    assert "│" not in narrow[0]
    assert narrow[1].rstrip().endswith("main ○ +33 ↑14")
    assert "…" in narrow[1]
    assert cell_len(narrow[1]) <= 28
    assert set(narrow[2].strip()) == {"─"}

    standalone = render_project_row(
        "Standalone workspace", "~/notes", Text(""), width=40, current=True, highlighted=False
    ).plain.splitlines()
    assert standalone[0].strip() == "✓ Standalone workspace"
    assert standalone[1].strip() == "~/notes"
    assert set(standalone[2].strip()) == {"─"}


def test_hidden_projects_are_pruned_from_cache_and_skipped_on_refresh(home, monkeypatch):
    visible = _repo(home / "work/demo.app")
    hidden = [
        _repo(home / ".nvm"),
        _repo(home / ".grok/marketplace-cache/demo.app"),
        _repo(visible / ".worktrees/branch"),
    ]
    cache = home / "config/projects.json"
    cache.parent.mkdir()
    cache.write_text(json.dumps([str(path) for path in [visible, *hidden]]))

    def load(workspace, refresh=False):
        return load_projects(workspace, refresh=refresh, cancelled=Event())[0]

    with monkeypatch.context() as patch:
        patch.setattr(agent_projects, "scan_projects", lambda *_: pytest.fail("unexpected scan"))
        assert load(home) == [visible]
        assert json.loads(cache.read_text()) == [str(visible)]
    assert load(home, refresh=True) == [visible]
    assert load(hidden[-1], refresh=True) == [hidden[-1], visible]
    assert json.loads(cache.read_text()) == [str(visible)]
    assert load(home) == [visible]

    cache.write_text(json.dumps([str(hidden[0])]))
    assert load(home) == [visible]


async def _open(app, pilot):
    app._input.set_draft("/project")
    await pilot.press("enter")
    await wait_until(lambda: isinstance(app.screen, ProjectPickerScreen), pilot)
    return app.screen.query_one(PickerList)


def test_project_list_uses_available_space_for_whole_entries(home, monkeypatch):
    from snow_agent.entrypoints.agent_tui import project_picker

    app = _app(home, home)
    projects = [home / f"repo-{index}" for index in range(24)]
    monkeypatch.setattr(project_picker, "load_projects", lambda *a, **kw: (projects, True))
    monkeypatch.setattr(project_picker, "read_repo_statuses", lambda *_: {})

    async def scenario():
        async with app.run_test(size=(90, 48)) as pilot:
            picker = await _open(app, pilot)
            await wait_until(lambda: picker.option_count >= len(projects), pilot)
            await pilot.pause()
            assert picker.size.height > 24 and picker.size.height % 3 == 0
            await pilot.press("up")
            await pilot.resize_terminal(90, 17)
            await pilot.pause()
            assert picker.size.height % 3 == 0
            assert picker.highlighted == picker.option_count - 1
            assert picker.scroll_y + picker.size.height == picker.virtual_size.height
            assert app.screen.query_one("#project-status").region.bottom < app.size.height

    asyncio.run(scenario())


def test_loading_empty_refresh_and_cancel(home, monkeypatch):
    workspace = home / "notes"
    workspace.mkdir()
    app = _app(home, workspace)
    scan = agent_projects.scan_projects
    release = Event()
    calls = []

    def blocked(root, cancelled):
        calls.append(cancelled)
        release.wait(5)
        return scan(root, cancelled)

    monkeypatch.setattr(agent_projects, "scan_projects", blocked)

    async def scenario():
        async with app.run_test(size=(80, 24)) as pilot:
            original = app.created_sessions[0]
            picker = await _open(app, pilot)
            await wait_until(lambda: bool(calls), pilot)
            status = app.screen.query_one("#project-status", Static)
            await wait_until(lambda: "Loading projects" in str(status.content), pilot)
            opened = str(picker.options[0].prompt).splitlines()
            assert opened[0].rstrip().endswith("Standalone workspace")
            assert "✓" in opened[0] and "~" not in opened[0]
            assert opened[0].startswith("│") and opened[1].startswith("│")
            assert "~/notes" in opened[1]
            assert set(opened[2].strip()) == {"─"}
            assert picker.highlighted == 0
            await pilot.press("ctrl+r", "ctrl+c")
            await wait_until(lambda: calls[0].is_set(), pilot)
            assert len(calls) == 1
            assert not app._exit_window_open and app._input.has_focus
            release.set()
            picker = await _open(app, pilot)
            status = app.screen.query_one("#project-status", Static)
            await wait_until(lambda: "No Git projects found" in str(status.content), pilot)
            _repo(home / "new-project")
            await pilot.press("ctrl+r")
            await wait_until(lambda: picker.option_count == 2, pilot)
            assert "new-project" in str(picker.options[1].prompt)
            await pilot.press("escape")
            assert app.created_sessions == [original]
            assert app.workspace_path == workspace

    try:
        asyncio.run(scenario())
    finally:
        release.set()


def test_project_switch_from_subdirectory_and_back(home):
    root = _repo(home / "original")
    workspace = root / "src"
    workspace.mkdir()
    target = _repo(home / "tools/demo")
    _repo(home / "other/demo")
    app = _app(home, workspace)

    async def scenario():
        async with app.run_test(size=(80, 24)) as pilot:
            controller = app._chat.runtime._state.binding.persistence
            original = app.created_sessions[0]
            original_id = controller.session_id
            app.submit_message("first turn")
            await wait_until(lambda: not app.turn_running, pilot)
            picker = await _open(app, pilot)
            await wait_until(
                lambda: picker.option_count == 3 and "topic ●" in str(picker.options[0].prompt),
                pilot,
            )
            current = str(picker.options[0].prompt).splitlines()
            assert current[0].rstrip().endswith("original") and "✓" in current[0]
            assert current[0].startswith("│") and current[1].startswith("│")
            assert "~" not in current[0]
            assert "~/original" in current[1]
            assert current[1].rstrip().endswith("topic ●")
            assert set(current[2].strip()) == {"─"}
            assert picker.virtual_size.height == 9
            assert picker.highlighted == 0
            await pilot.press("enter")
            assert app.created_sessions == [original] and app.workspace_path == workspace

            picker = await _open(app, pilot)
            await wait_until(lambda: picker.option_count == 3, pilot)
            field = app.screen.query_one(Input)
            assert field.has_focus
            field.value = "DEMO"
            await wait_until(lambda: picker.option_count == 2, pilot)
            await pilot.press("down")
            assert "tools/demo" in str(picker.options[picker.highlighted].prompt)
            _repo(home / "aaa/demo")
            await pilot.press("ctrl+r")
            await wait_until(lambda: picker.option_count == 3, pilot)
            assert field.value == "DEMO"
            assert "tools/demo" in str(picker.options[picker.highlighted].prompt)
            await pilot.resize_terminal(52, 14)
            await pilot.press("enter")
            await wait_until(lambda: app.workspace_path == target, pilot)
            assert app._input.has_focus
            assert app.workspace_path == app._chat.workspace
            assert app._chat.runtime._state.binding.tools.root == target
            assert app._chat.runtime._state.binding.tools.interaction.attached
            assert app._chat.mode == "auto"
            assert app._branch == "topic" and "~/tools/demo" in last_screen(app)
            assert app.created_sessions[-1] is not original and not (
                app.created_sessions[-1].conversation_history
            )
            assert controller.session_id != original_id
            assert controller.cwd == str(target) and not controller.persisted
            assert controller.store.latest_session_for_cwd(str(workspace)).session_id == original_id
            app.submit_message("second turn")
            await wait_until(lambda: not app.turn_running, pilot)
            saved = controller.store.latest_session_for_cwd(str(target))
            assert saved.session_id == controller.session_id
            assert saved.turn_count == 1

            picker = await _open(app, pilot)
            await wait_until(lambda: picker.option_count == 4, pilot)
            assert "✓ demo" in str(picker.options[0].prompt)
            app.screen.query_one(Input).value = "no match"
            await wait_until(lambda: picker.highlighted is None, pilot)
            await pilot.press("enter")
            assert isinstance(app.screen, ProjectPickerScreen)
            app.screen.query_one(Input).value = "original"
            await wait_until(lambda: picker.option_count == 1, pilot)
            await pilot.press("enter")
            assert app.workspace_path == root

    asyncio.run(scenario())


def test_stale_selection_keeps_workspace_and_session(home):
    workspace = home / "scratch"
    workspace.mkdir()
    target = _repo(home / "other")
    app = _app(home, workspace)

    async def scenario():
        async with app.run_test() as pilot:
            original = app.created_sessions[0]
            picker = await _open(app, pilot)
            await wait_until(lambda: picker.option_count == 2, pilot)
            target.rename(home / "moved")
            await pilot.press("down", "enter")
            assert "project_missing" in transcript(app)
            assert app.created_sessions == [original] and app.workspace_path == workspace

    asyncio.run(scenario())


def test_refresh_failure_preserves_choices_and_can_return_to_standalone(home, monkeypatch):
    workspace = home / "scratch"
    workspace.mkdir()
    target = _repo(home / "demo")
    app = _app(home, workspace)

    def failed_scan(*args):
        raise PermissionError

    async def scenario():
        async with app.run_test() as pilot:
            picker = await _open(app, pilot)
            await wait_until(lambda: picker.option_count == 2, pilot)
            await pilot.press("down")
            monkeypatch.setattr(agent_projects, "scan_projects", failed_scan)
            await pilot.press("ctrl+r")
            status = app.screen.query_one("#project-status", Static)
            await wait_until(lambda: "Could not scan" in str(status.content), pilot)
            assert picker.highlighted == 1
            await pilot.press("enter")
            assert app.workspace_path == target
            picker = await _open(app, pilot)
            await wait_until(lambda: picker.option_count == 2, pilot)
            assert "Standalone workspace" in str(picker.options[1].prompt)
            await pilot.press("down", "enter")
            assert app.workspace_path == workspace and not app._branch

    asyncio.run(scenario())
