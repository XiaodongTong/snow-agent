"""TUI ``/worktree`` commands, ``WorktreeConfirmScreen`` card, status/banner/exit
integration, and end-to-end ``EnterWorktree`` approval/rejection flows.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from textual.widgets import OptionList, Static, TextArea

from _agent_tui_harness import (
    FakeTuiSession,
    assert_inline_card,
    isolated_models_path,
    make_app,
    make_entries,
    transcript_lines,
    wait_until,
)
from snow_agent.core.agent_capability_tools import AgentTools
from snow_agent.core.agent_loop import AgentSession
from snow_agent.core.agent_models import ModelEntry
from snow_agent.core.agent_plan import AUTO, PLAN
from snow_agent.core.agent_runtime import ONESHOT_CAPABILITIES, AgentRuntime, RuntimeSpec
from snow_agent.core.agent_worktree import ENTER_WORKTREE_TOOL, list_worktrees
from snow_agent.core.model_messages import ToolCall
from snow_agent.entrypoints import tui
from snow_agent.entrypoints.agent_tui.commands import CHAT_COMMANDS
from snow_agent.entrypoints.agent_tui.status import status_metadata
from snow_agent.entrypoints.agent_tui.worktree_commands import WorktreeConfirmScreen
from test_agent_plan import install_adapter, names, results


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(tmp_path: Path, name: str = "repo") -> Path:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "app.txt").write_text("origin-v1\n", encoding="utf-8")
    _git(repo, "add", "app.txt")
    _git(repo, "commit", "-m", "initial commit")
    return repo


def _make_worktree_app(
    tmp_path: Path,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    config_dir: Path | None = None,
) -> Any:
    cfg = config_dir or (tmp_path / "snow-cfg")
    cfg.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("SNOW_AGENT_NOTIFY", "0")
    first, second = make_entries(tmp_path)
    created: list[Any] = []

    def factory(entry: Any, tools: Any, thinking: Any = None) -> Any:
        session = AgentSession(entry, tools, primer=tools.primer())
        created.append(session)
        return session

    app = tui.AgentTuiApp(
        entries=(first, second),
        entry=first,
        tools=AgentTools(repo, config_dir=cfg),
        workspace=repo,
        session_factory=factory,
        config_path=isolated_models_path(tmp_path, first, second),
    )
    app.created_sessions = created
    return app


async def _send(app: Any, pilot: Any, text: str) -> None:
    app.query_one("#input", TextArea).text = text
    await pilot.press("enter")


async def _wait_for_card(app: Any, pilot: Any) -> None:
    await wait_until(lambda: app._plan.card_open(), pilot)
    await pilot.pause()
    assert_inline_card(app)


def _card_text(app: Any) -> str:
    return "\n".join(str(widget.content) for widget in app.screen.query(Static))


def _ws_bar(app: Any) -> str:
    return str(app.query_one("#workspace", Static).content)


def _rows(option_list: OptionList) -> list[str]:
    return [
        str(option_list.get_option_at_index(index).prompt)[2:]
        for index in range(option_list.option_count)
    ]


# ---- command registration & status formatting ---------------------------------


def test_worktree_command_registered_without_displacing_model() -> None:
    assert CHAT_COMMANDS[1]["name"] == "/model"
    names_list = [cmd["name"] for cmd in CHAT_COMMANDS]
    assert "/worktree" in names_list
    assert names_list.index("/worktree") > 1


def test_status_metadata_shows_worktree_indicator_and_degrades_cleanly() -> None:
    ws_wide, model_wide = status_metadata(
        100,
        path="~/repo-wt",
        branch="snow/wt/feat-x",
        model="gpt-6-luna",
        thinking="medium",
        views=(),
        usage=None,
        mode="auto",
        worktree="feat-x",
    )
    assert "wt:feat-x" in ws_wide.plain
    assert "snow/wt/feat-x" in ws_wide.plain
    assert "gpt-6-luna" in model_wide.plain

    ws_narrow, model_narrow = status_metadata(
        24,
        path="~/very/long/path/to/worktree",
        branch="snow/wt/feat-x",
        model="gpt-6-luna",
        thinking="medium",
        views=("final-only",),
        usage=None,
        mode="plan",
        worktree="feat-x",
    )
    assert "wt:feat-x" in ws_narrow.plain
    assert "plan" in model_narrow.plain


# ---- WorktreeConfirmScreen card unit tests ------------------------------------


def test_worktree_confirm_card_renders_literal_markup_and_dirty_warning(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    app = make_app(tmp_path, {first.id: FakeTuiSession(first, [])}, first, second)
    preview = {
        "name": "feat-literal",
        "branch": "snow/wt/feat-literal",
        "base_ref": "main",
        "base_commit": "0123456789abcdef0123456789abcdef01234567",
        "short_commit": "0123456789ab",
        "origin_repo_root": str(tmp_path / "repo"),
        "origin_cwd": str(tmp_path / "repo"),
        "dirty_origin": True,
        "exists": False,
        "reason": "Isolate [bold][red]dangerous[/red][/bold] refactor",
    }

    async def scenario() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            results_out: list[Any] = []
            app.push_screen(
                WorktreeConfirmScreen(preview, app.cancel_exit_window), results_out.append
            )
            await pilot.pause()
            text = _card_text(app)
            assert "feat-literal" in text
            assert "snow/wt/feat-literal" in text
            assert "main (0123456789ab)" in text
            # markup=False must preserve Rich markup tokens literally
            assert "Isolate [bold][red]dangerous[/red][/bold] refactor" in text
            # dirty_origin warning must explain origin changes stay in origin
            assert "uncommitted changes in the origin workspace" in text
            assert "NOT be carried" in text
            options = app.screen.query_one("#worktree-options", OptionList)
            assert _rows(options) == [
                "Approve and enter worktree",
                "Reject (stay in current workspace)",
            ]
            # Approve first option
            await pilot.press("enter")
            await wait_until(lambda: bool(results_out), pilot)
            assert results_out == [
                {"approved": True, "name": "feat-literal", "base_ref": "main"}
            ]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("action", "expected_status"),
    [
        ("reject", "rejected"),
        ("escape", "cancelled"),
        ("ctrl+c", "cancelled"),
    ],
)
def test_worktree_confirm_card_reject_and_cancel_keys(
    tmp_path: Path, action: str, expected_status: str
) -> None:
    first, second = make_entries(tmp_path)
    app = make_app(tmp_path, {first.id: FakeTuiSession(first, [])}, first, second)
    preview = {
        "name": "feat-cancel",
        "branch": "snow/wt/feat-cancel",
        "base_ref": "HEAD",
        "short_commit": "abcdef123456",
        "dirty_origin": False,
        "exists": False,
        "reason": "Try clean branch",
    }

    async def scenario() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            results_out: list[Any] = []
            app.push_screen(
                WorktreeConfirmScreen(preview, app.cancel_exit_window), results_out.append
            )
            await pilot.pause()
            text = _card_text(app)
            assert "uncommitted changes in the origin workspace" not in text
            if action == "reject":
                await pilot.press("down", "enter")
            else:
                await pilot.press(action)
            await wait_until(lambda: bool(results_out), pilot)
            assert results_out == [{"approved": False, "status": expected_status}]
            assert not app._exit_window_open

    asyncio.run(scenario())


# ---- /worktree slash command lifecycle ----------------------------------------


def test_worktree_slash_commands_enter_status_list_exit_and_preserve_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    seen_histories: list[int] = []

    def script(entry: ModelEntry, history: Any, schemas: list[dict]) -> str:
        seen_histories.append(len(history))
        return f"seen-{len(history)}"

    install_adapter(monkeypatch, script)
    app = _make_worktree_app(tmp_path, repo, monkeypatch)

    async def scenario() -> None:
        async with app.run_test(size=(110, 30)) as pilot:
            # Turn 1 before entering worktree
            await _send(app, pilot, "turn one in origin")
            await wait_until(lambda: not app.turn_running, pilot)
            await pilot.pause()
            session_id_before = app._chat.session_id

            # /worktree status outside worktree
            await _send(app, pilot, "/worktree status")
            await pilot.pause()
            joined = "\n".join(transcript_lines(app))
            assert "none (working directly in current workspace)" in joined

            # /worktree list when none exist
            await _send(app, pilot, "/worktree list")
            await pilot.pause()
            assert "No managed worktrees for this repository." in "\n".join(transcript_lines(app))

            # Make origin dirty so dirty-origin warning appears on /worktree enter
            (repo / "uncommitted.txt").write_text("dirty\n", encoding="utf-8")

            # /worktree enter feat-slash
            await _send(app, pilot, "/worktree enter feat-slash")
            await pilot.pause()
            assert app._chat.worktree is not None
            assert app._chat.worktree.name == "feat-slash"
            assert app._chat.session_id == session_id_before
            wt_path = app._chat.worktree.worktree_path
            assert app.workspace_path.resolve() == wt_path.resolve()
            assert not (wt_path / "uncommitted.txt").exists()
            assert "wt:feat-slash" in _ws_bar(app)
            assert ("Worktree", "feat-slash (snow/wt/feat-slash)") in app._session_info()
            joined = "\n".join(transcript_lines(app))
            assert "Worktree entered" in joined
            assert "snow/wt/feat-slash" in joined
            assert "Uncommitted changes in the origin workspace" in joined

            # Turn 2 inside worktree keeps Turn 1 history
            await _send(app, pilot, "turn two in worktree")
            await wait_until(lambda: not app.turn_running, pilot)
            await pilot.pause()
            assert len(seen_histories) == 2
            assert seen_histories[1] > seen_histories[0]

            # /worktree (bare) == status inside managed worktree
            await _send(app, pilot, "/worktree")
            await pilot.pause()
            joined = "\n".join(transcript_lines(app))
            assert "active (isolated worktree)" in joined
            assert "0 commit(s)" in joined

            # /worktree list shows feat-slash as active & clean
            await _send(app, pilot, "/worktree list")
            await pilot.pause()
            joined = "\n".join(transcript_lines(app))
            assert "Managed worktrees · 1" in joined
            assert "feat-slash" in joined
            assert "active" in joined

            # /worktree exit (without --remove) keeps worktree & branch
            await _send(app, pilot, "/worktree exit")
            await pilot.pause()
            assert app._chat.worktree is None
            assert app.workspace_path.resolve() == repo.resolve()
            assert "wt:feat-slash" not in _ws_bar(app)
            assert wt_path.is_dir()
            joined = "\n".join(transcript_lines(app))
            assert "kept worktree and branch intact" in joined

            # Re-enter with auto-generated name and test /worktree exit --remove (clean)
            await _send(app, pilot, "/worktree enter")
            await pilot.pause()
            assert app._chat.worktree is not None
            auto_name = app._chat.worktree.name
            auto_path = app._chat.worktree.worktree_path
            assert auto_name.startswith("wt-")
            assert auto_path.is_dir()

            await _send(app, pilot, "/worktree exit --remove")
            await pilot.pause()
            assert app._chat.worktree is None
            assert not auto_path.exists()
            joined = "\n".join(transcript_lines(app))
            assert "removed (branch deleted)" in joined

            # Re-attach feat-slash, dirty it, and verify /worktree exit --remove keeps it
            await _send(app, pilot, "/worktree enter feat-slash")
            await pilot.pause()
            (wt_path / "dirty_wt.txt").write_text("keep me\n", encoding="utf-8")
            await _send(app, pilot, "/worktree exit --remove")
            await pilot.pause()
            assert app._chat.worktree is None
            assert wt_path.is_dir()
            joined = "\n".join(transcript_lines(app))
            assert "kept ·" in joined
            assert "uncommitted changes" in joined

            # Turn 3 back in origin still preserves prior conversation history
            await _send(app, pilot, "turn three back in origin")
            await wait_until(lambda: not app.turn_running, pilot)
            await pilot.pause()
            assert len(seen_histories) == 3
            assert seen_histories[2] > seen_histories[1]

    asyncio.run(scenario())


# ---- EnterWorktree confirmation card full integration -------------------------


def test_enter_worktree_approval_flushes_holds_same_batch_and_switches_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    (repo / "dirty_origin.txt").write_text("leave in origin\n", encoding="utf-8")
    step = {"n": 0}

    def script(entry: ModelEntry, history: Any, schemas: list[dict]) -> Any:
        step["n"] += 1
        paired = results(history)
        if step["n"] == 1:
            assert ENTER_WORKTREE_TOOL in names(schemas)
            return [
                ToolCall(
                    "wt1",
                    ENTER_WORKTREE_TOOL,
                    {
                        "name": "feat-approved",
                        "reason": "Isolate [red]experimental[/red] edits",
                    },
                ),
                ToolCall(
                    "e1",
                    "Edit",
                    {
                        "file_path": "app.txt",
                        "old_string": "origin-v1",
                        "new_string": "should-not-run-in-same-batch",
                    },
                ),
            ]
        if step["n"] == 2:
            assert paired["wt1"]["ok"] is True
            assert paired["wt1"]["data"]["status"] == "entered"
            # Same-batch Edit MUST be suspended (not executed)
            assert paired["e1"]["ok"] is False
            assert paired["e1"]["error"]["code"] == "worktree_switched"
            assert "Not executed" in paired["e1"]["error"]["message"]
            # EnterWorktree is no longer offered once inside a managed worktree
            assert ENTER_WORKTREE_TOOL not in names(schemas)
            return "entered worktree cleanly"
        if step["n"] == 3:
            return [
                ToolCall(
                    "e2",
                    "Edit",
                    {
                        "file_path": "app.txt",
                        "old_string": "origin-v1",
                        "new_string": "worktree-v2",
                    },
                )
            ]
        return "edited in worktree"

    install_adapter(monkeypatch, script)
    app = _make_worktree_app(tmp_path, repo, monkeypatch)

    async def scenario() -> None:
        async with app.run_test(size=(110, 30)) as pilot:
            await _send(app, pilot, "isolate my changes please")
            await _wait_for_card(app, pilot)
            assert isinstance(app.screen, WorktreeConfirmScreen)
            assert app.turn_running
            # Live transcript must be flushed to scrollback BEFORE card opens
            assert "isolate my changes please" in "\n".join(transcript_lines(app))
            card = _card_text(app)
            assert "feat-approved" in card
            assert "Isolate [red]experimental[/red] edits" in card
            assert "uncommitted changes in the origin workspace" in card

            # Approve
            await pilot.press("enter")
            await wait_until(lambda: not app.turn_running, pilot)
            await pilot.pause()

            assert app._chat.worktree is not None
            assert app._chat.worktree.name == "feat-approved"
            wt_path = app._chat.worktree.worktree_path
            assert app.workspace_path.resolve() == wt_path.resolve()
            assert "wt:feat-approved" in _ws_bar(app)
            # Same-batch Edit did NOT touch origin or worktree
            assert (repo / "app.txt").read_text(encoding="utf-8") == "origin-v1\n"
            assert (wt_path / "app.txt").read_text(encoding="utf-8") == "origin-v1\n"
            joined = "\n".join(transcript_lines(app))
            assert "worktree approved · entered feat-approved (snow/wt/feat-approved)" in joined
            assert "entered worktree cleanly" in joined

            # Next turn executes Edit inside the new worktree, leaving origin untouched
            await _send(app, pilot, "now edit app.txt")
            await wait_until(lambda: not app.turn_running, pilot)
            await pilot.pause()
            assert (wt_path / "app.txt").read_text(encoding="utf-8") == "worktree-v2\n"
            assert (repo / "app.txt").read_text(encoding="utf-8") == "origin-v1\n"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("gesture", "expected_status", "expected_summary"),
    [
        ("reject", "rejected", "worktree request rejected · staying in current workspace"),
        ("escape", "cancelled", "worktree request cancelled · staying in current workspace"),
        ("ctrl+c", "cancelled", "worktree request cancelled · staying in current workspace"),
    ],
)
def test_enter_worktree_rejection_blocks_same_batch_edit_and_never_quits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    gesture: str,
    expected_status: str,
    expected_summary: str,
) -> None:
    repo = _init_repo(tmp_path)

    def script(entry: ModelEntry, history: Any, schemas: list[dict]) -> Any:
        paired = results(history)
        if not paired:
            return [
                ToolCall(
                    "wt1",
                    ENTER_WORKTREE_TOOL,
                    {"name": "never-created", "reason": "Try worktree"},
                ),
                ToolCall(
                    "e1",
                    "Edit",
                    {
                        "file_path": "app.txt",
                        "old_string": "origin-v1",
                        "new_string": "mutated-origin",
                    },
                ),
            ]
        assert paired["wt1"]["ok"] is True
        assert paired["wt1"]["data"]["approved"] is False
        assert paired["wt1"]["data"]["status"] == expected_status
        assert paired["e1"]["ok"] is False
        assert paired["e1"]["error"]["code"] == "worktree_rejected"
        assert "Not executed" in paired["e1"]["error"]["message"]
        return "stayed in origin"

    install_adapter(monkeypatch, script)
    app = _make_worktree_app(tmp_path, repo, monkeypatch)

    async def scenario() -> None:
        async with app.run_test(size=(110, 30)) as pilot:
            await _send(app, pilot, "try a worktree")
            await _wait_for_card(app, pilot)
            assert isinstance(app.screen, WorktreeConfirmScreen)
            if gesture == "reject":
                await pilot.press("down", "enter")
            else:
                await pilot.press(gesture)
            await wait_until(lambda: not app.turn_running, pilot)
            await pilot.pause()

            assert app._chat.worktree is None
            assert app.workspace_path.resolve() == repo.resolve()
            assert list_worktrees(repo) == ()
            # Origin file MUST NOT have been edited by the suspended Edit call
            assert (repo / "app.txt").read_text(encoding="utf-8") == "origin-v1\n"
            # ctrl+c on card MUST NOT trigger app quit or exit window
            assert not app._exit_window_open
            assert not app._closed
            joined = "\n".join(transcript_lines(app))
            assert expected_summary in joined
            assert "stayed in origin" in joined
            assert "turn cancelled" not in joined.lower()

    asyncio.run(scenario())


# ---- Exposure boundaries: Plan mode and agent run -----------------------------


def test_plan_mode_and_agent_run_do_not_expose_enter_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    cfg = tmp_path / "snow-cfg"
    cfg.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(cfg))
    app = _make_worktree_app(tmp_path, repo, monkeypatch, config_dir=cfg)

    async def scenario() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            assert app._chat.mode == AUTO
            assert ENTER_WORKTREE_TOOL in names(app.created_sessions[0]._schemas())
            await pilot.press("shift+tab")
            await wait_until(lambda: app._chat.mode == PLAN, pilot)
            assert ENTER_WORKTREE_TOOL not in names(app.created_sessions[0]._schemas())

    asyncio.run(scenario())

    # Non-interactive agent run (ONESHOT_CAPABILITIES) must never expose EnterWorktree
    first, _ = make_entries(tmp_path)
    seen_schemas: list[list[str]] = []

    def oneshot_script(entry: ModelEntry, history: Any, schemas: list[dict]) -> str:
        seen_schemas.append(names(schemas))
        return "oneshot-ok"

    install_adapter(monkeypatch, oneshot_script)
    rt = AgentRuntime.open(
        RuntimeSpec(
            capabilities=ONESHOT_CAPABILITIES,
            entries=(first,),
            entry=first,
            cwd=repo,
            use_persistence=False,
        )
    )
    try:
        async def _run_once() -> Any:
            rt.submit("check schemas")
            return await rt.wait_for_completion()

        outcome = asyncio.run(_run_once())
        assert outcome.ok is True
        assert seen_schemas and ENTER_WORKTREE_TOOL not in seen_schemas[0]
    finally:
        rt.close_sync()


# ---- Exit while in managed worktree (component + PTY) -------------------------


def test_exiting_tui_while_in_worktree_prints_cleanup_hint_and_keeps_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_repo(tmp_path)
    app = _make_worktree_app(tmp_path, repo, monkeypatch)
    wt_path_holder: dict[str, Path] = {}

    async def scenario() -> None:
        async with app.run_test(size=(110, 30)) as pilot:
            await _send(app, pilot, "/worktree enter keep-on-exit")
            await pilot.pause()
            assert app._chat.worktree is not None
            wt_path_holder["path"] = app._chat.worktree.worktree_path
            await _send(app, pilot, "/exit")
            await pilot.pause()

    asyncio.run(scenario())

    lines = transcript_lines(app)
    joined = "\n".join(lines)
    unwrapped = "".join(line.strip() for line in lines)
    assert "keep-on-exit" in joined
    assert "snow/wt/keep-on-exit" in joined
    assert str(wt_path_holder["path"]) in unwrapped
    assert "snow agent worktree remove keep-on-exit" in joined
    assert wt_path_holder["path"].is_dir()


@pytest.mark.skipif(os.name != "posix", reason="the PTY harness is POSIX-only")
def test_pty_worktree_status_and_exit_note_keeps_worktree_intact(tmp_path: Path) -> None:
    from test_agent_first_run_e2e import _ENTER, LocalEndpoints, PtyCli, _chat_env

    repo = _init_repo(tmp_path, "pty-repo")
    endpoints = LocalEndpoints()
    cli: PtyCli | None = None
    try:
        env = _chat_env(tmp_path, endpoints)
        env["SNOW_AGENT_NOTIFY"] = "0"
        cfg = Path(env["SNOW_AGENT_CONFIG_DIR"])
        cli = PtyCli(
            ["agent", "chat", "--cwd", str(repo), "--worktree", "pty-wt"],
            env=env,
            cwd=repo,
        )
        cli.wait_for("wt:pty-wt", timeout=30.0)
        cli.send_and_wait("/worktree status", "/worktree status")
        cli.send(_ENTER)
        cli.wait_for("active (isolated worktree)", timeout=15.0)
        cli.send_and_wait("/exit", "/exit")
        cli.send(_ENTER)
        code = cli.wait_exit(timeout=15.0)
        assert code == 0
        screen = cli.screen_text()
        assert "snow/wt/pty-wt" in screen
        assert "snow agent worktree remove pty-wt" in screen
        managed = list_worktrees(repo, config_dir=cfg)
        assert len(managed) == 1
        assert managed[0].meta.name == "pty-wt"
        assert managed[0].exists is True
    finally:
        if cli is not None:
            cli.close()
        endpoints.stop()
