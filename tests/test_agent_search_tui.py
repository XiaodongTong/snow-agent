"""Configure Web Search in /connect and use the resulting keys in the same session."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from textual.widgets import Input, OptionList, Static

from _agent_tui_harness import (
    FakeTuiSession,
    WaitCancel,
    make_entries,
    screen_query,
    transcript,
    type_text,
    wait_until,
)
from _web_harness import LocalWeb
from snow_agent.core.agent_capability_tools import AgentTools
from snow_agent.core.agent_loop import TurnCancelled
from snow_agent.core.provider_catalog import ProviderCatalog
from snow_agent.core.search_config import load_search_config, resolve_search_config_path
from snow_agent.core.search_providers import SEARCH_PROVIDERS
from snow_agent.entrypoints import tui

TAVILY_KEY = "tvly-TUI-KEY-MARKER-a1b2c3"
EXA_KEY = "exa-TUI-KEY-MARKER-d4e5f6"


@pytest.fixture(autouse=True)
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The configuration directory lives inside the workspace, so the file
    tools could reach the stored credential by relative path."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(config_dir))
    for var in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    return config_dir


def make_app(tmp_path: Path, sessions: dict[str, FakeTuiSession], **collaborators: Any) -> tuple:
    """The chat app over the real composite tools, rooted at ``tmp_path``."""
    workspace = tmp_path
    tools = AgentTools(workspace)
    first, _second = make_entries(tmp_path)

    def factory(entry: Any, tools: Any, thinking: Any = None) -> FakeTuiSession:
        session = sessions.setdefault(entry.id, FakeTuiSession(entry, []))
        created.append(session)
        return session

    created: list[FakeTuiSession] = []
    app = tui.AgentTuiApp(
        entries=(first,),
        entry=first,
        tools=tools,
        workspace=workspace,
        session_factory=factory,
        config_path=tmp_path / "models.yaml",
        catalog_loader=lambda: ProviderCatalog({}),
        **collaborators,
    )
    app.created_sessions = created
    return app, tools


async def open_search(app: Any, pilot: Any, *keys: str) -> None:
    app._input.text = "/connect"
    await pilot.pause()
    await pilot.press("enter")
    await wait_until(lambda: bool(screen_query(app, "#provider-list")), pilot)
    await pilot.press("right")
    assert "[Web Search]" in str(app.screen.query_one("#connect-tabs", Static).content)
    assert app.screen.focused.id == "search-provider-options"
    if keys:
        await pilot.press(*keys)


def key_input(app: Any) -> Input:
    """The masked key entry of the open modal."""
    return app.screen.query_one("#search-key-input", Input)


async def add_key(pilot: Any, app: Any, key: str) -> None:
    """Type the key into the masked modal and confirm."""
    await wait_until(lambda: key_input(app).has_focus, pilot)
    await type_text(pilot, key)
    await pilot.press("enter")


def picker_rows(app: Any) -> list[str]:
    options = app.screen.query_one("#search-provider-options", OptionList)
    return [str(options.get_option_at_index(index).prompt) for index in range(options.option_count)]


def test_search_picker_can_add_replace_and_cancel_keys(tmp_path: Path) -> None:
    app, _tools = make_app(tmp_path, {})

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await open_search(app, pilot)
            assert app.screen.outer_size == app.size
            rows = picker_rows(app)
            assert any("Exa" in line and "Not configured" in line for line in rows)
            assert any("Tavily" in line and "Not configured" in line for line in rows)
            assert app._input.text == ""
            await pilot.press("down", "enter")
            assert key_input(app).has_focus
            await add_key(pilot, app, TAVILY_KEY)
            await wait_until(lambda: "Saved the Tavily" in transcript(app), pilot)
            assert len(app.screen_stack) == 1 and app._input.has_focus

            await open_search(app, pilot)
            assert any(
                "Tavily" in line and "Configured · Default" in line for line in picker_rows(app)
            )
            await pilot.press("down", "enter")
            await type_text(pilot, "discard-this-key")
            await pilot.press("ctrl+c")
            assert len(app.screen_stack) == 2
            assert app.screen.focused.id == "search-provider-options"
            assert TAVILY_KEY in resolve_search_config_path().read_text(encoding="utf-8")
            assert not app._exit_window_open
            await pilot.press("enter")  # the picker kept the selected provider
            assert key_input(app).value == ""
            replacement = "replacement-tavily-key"
            await add_key(pilot, app, replacement)
            await wait_until(lambda: transcript(app).count("Saved the Tavily") == 2, pilot)
            stored = resolve_search_config_path().read_text(encoding="utf-8")
            assert replacement in stored and TAVILY_KEY not in stored
            assert "discard-this-key" not in stored
            assert all(
                key not in transcript(app) for key in (TAVILY_KEY, replacement, "discard-this-key")
            )

    asyncio.run(scenario())


def test_search_save_uses_confirmed_provider_when_highlight_moves(tmp_path: Path) -> None:
    app, _tools = make_app(tmp_path, {})

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await open_search(app, pilot)
            options = app.screen.query_one("#search-provider-options", OptionList)
            assert options.highlighted_option.id == "exa"

            # Confirm Exa, then move the highlight before the selection message is handled.
            options.action_select()
            options.action_cursor_down()
            assert options.highlighted_option.id == "tavily"

            await add_key(pilot, app, EXA_KEY)
            await wait_until(lambda: len(app.screen_stack) == 1, pilot)
            config = load_search_config()
            assert config.default_id == "exa"
            assert [(entry.id, entry.api_key) for entry in config.entries] == [("exa", EXA_KEY)]
            assert "Saved the Exa search credential" in transcript(app)

    asyncio.run(scenario())


def test_search_add_reads_the_key_behind_a_mask_and_never_prints_it(tmp_path: Path) -> None:
    app, tools = make_app(tmp_path, {})

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await open_search(app, pilot, "down", "enter")
            await wait_until(lambda: bool(screen_query(app, "#search-key-input")), pilot)
            assert app.screen.outer_size == app.size
            assert key_input(app).password is True  # typed characters are masked
            assert "app.tavily.com" not in transcript(app)  # the key hint stays in the modal

            await add_key(pilot, app, TAVILY_KEY)
            await wait_until(lambda: "Saved the Tavily search credential" in transcript(app), pilot)
            assert len(app.screen_stack) == 1  # the modal closed
            text = transcript(app)
            # The note wraps at the terminal width; compare it without whitespace.
            unwrapped = "".join(text.split())
            assert "SavedtheTavilysearchcredential;itisthedefault;WebSearchusesitfromnowon." in (
                unwrapped
            )
            assert TAVILY_KEY not in text  # never in the transcript (the scrollback)
            assert TAVILY_KEY not in app._input.text
            assert TAVILY_KEY not in "".join(app._input.draft_history)

            stored = resolve_search_config_path().read_text(encoding="utf-8")
            assert TAVILY_KEY in stored and "default_provider: tavily" in stored

            # The saved credential is readable through the file tools.
            read_back = tools.execute("Read", {"file_path": "config/config.yaml"})
            assert read_back["ok"] is True

    asyncio.run(scenario())


def test_search_add_cancel_leaves_no_config_file(tmp_path: Path) -> None:
    """Cancelling the modal saves nothing and keeps the session untouched."""
    app, tools = make_app(tmp_path, {})

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            assert tools.execute("Read", {"file_path": "config/config.yaml"})["error"]["code"] == (
                "not_found"
            )
            await open_search(app, pilot, "enter")
            await wait_until(lambda: bool(screen_query(app, "#search-key-input")), pilot)
            await pilot.press("escape", "escape")
            await pilot.pause()
            assert len(app.screen_stack) == 1
            assert not resolve_search_config_path().exists()  # nothing was saved
            assert "exa" not in "".join(app._input.draft_history)

    asyncio.run(scenario())


def test_search_add_requires_a_key_and_can_be_cancelled(tmp_path: Path) -> None:
    app, _tools = make_app(tmp_path, {})

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await open_search(app, pilot, "enter")
            await wait_until(lambda: bool(screen_query(app, "#search-key-input")), pilot)
            await wait_until(lambda: key_input(app).has_focus, pilot)
            await pilot.press("enter")  # empty key: stays on the modal and says why
            await pilot.pause()
            assert len(app.screen_stack) == 2
            status = app.screen.query_one("#search-key-status", Static)
            assert "Enter the API key" in str(status.content)
            await type_text(pilot, EXA_KEY)
            await pilot.press("escape", "escape")
            await pilot.pause()
            assert len(app.screen_stack) == 1
            assert not resolve_search_config_path().exists()
            assert EXA_KEY not in transcript(app)

    asyncio.run(scenario())


def test_search_unconfigured_actions_and_unknown_chat_command(tmp_path: Path) -> None:
    app, _tools = make_app(tmp_path, {})

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.execute_command("/search")
            assert "Unknown command" in transcript(app)
            await open_search(app, pilot)
            for action in ("d", "ctrl+x"):
                await pilot.press(action)
                status = app.screen.query_one("#search-key-status", Static)
                assert "Add a key" in str(status.content)
                assert not resolve_search_config_path().exists()
                await pilot.press("down")
            await pilot.press("escape")
            assert app._input.has_focus

    asyncio.run(scenario())


def test_search_full_loop_adds_both_sets_the_default_and_removes(tmp_path: Path) -> None:
    app, _tools = make_app(tmp_path, {})

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await open_search(app, pilot, "down", "enter")
            await wait_until(lambda: bool(screen_query(app, "#search-key-input")), pilot)
            await add_key(pilot, app, TAVILY_KEY)
            await wait_until(lambda: "Saved the Tavily" in transcript(app), pilot)

            await open_search(app, pilot, "enter")
            await wait_until(lambda: bool(screen_query(app, "#search-key-input")), pilot)
            await add_key(pilot, app, EXA_KEY)
            await wait_until(lambda: "Saved the Exa" in transcript(app), pilot)
            assert "Saved the Exa search credential; WebSearch uses it from now on." in transcript(
                app
            )  # exa is not the default, so the note does not say so

            await open_search(app, pilot)
            rows = picker_rows(app)
            exa = next(line for line in rows if "Exa" in line)
            tavily = next(line for line in rows if "Tavily" in line)
            assert exa.index("Configured") == tavily.index("Configured")
            assert tavily.endswith("Configured · Default")
            await pilot.press("escape")

            await open_search(app, pilot, "d")
            await wait_until(lambda: "Default search provider: exa" in transcript(app), pilot)

            await open_search(app, pilot, "ctrl+x")
            removed = "Removed search provider 'exa'; the default is now tavily"
            await wait_until(lambda: removed in transcript(app), pilot)
            assert "default_provider: tavily" in resolve_search_config_path().read_text(
                encoding="utf-8"
            )
            assert EXA_KEY not in transcript(app) and TAVILY_KEY not in transcript(app)

    asyncio.run(scenario())


def test_search_refused_while_a_turn_is_running_keeps_the_draft(tmp_path: Path) -> None:
    sessions: dict[str, FakeTuiSession] = {}
    app, _tools = make_app(tmp_path, sessions)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            session = app.created_sessions[0]
            session.turns = [[WaitCancel(), TurnCancelled(files=())]]
            app._input.text = "hello"
            await pilot.press("enter")
            await wait_until(lambda: app.turn_running, pilot)

            await type_text(pilot, "/connect")
            await pilot.press("enter")
            await wait_until(
                lambda: "Finish or cancel the current turn" in transcript(app), pilot
            )
            assert len(app.screen_stack) == 1  # no modal opened
            assert app._input.text == "/connect"  # the draft stays for later

            await pilot.press("ctrl+c")  # stop the turn before teardown
            await wait_until(lambda: not app.turn_running, pilot)

    asyncio.run(scenario())


def test_a_failed_save_reports_the_error_without_the_key(tmp_path: Path) -> None:
    from snow_agent.core.errors import SnowError

    def failing_adder(provider_id: str, key: str) -> dict:
        raise SnowError(
            "search_config_invalid",
            "The search configuration could not be written.",
            next_steps=("Retry, or run 'snow-agent agent search add'.",),
        )

    app, _tools = make_app(tmp_path, {}, search_adder=failing_adder)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await open_search(app, pilot, "down", "enter")
            await wait_until(lambda: bool(screen_query(app, "#search-key-input")), pilot)
            await add_key(pilot, app, TAVILY_KEY)
            status = app.screen.query_one("#search-key-status", Static)
            await wait_until(lambda: "error[search_config_invalid]" in str(status.content), pilot)
            assert "snow-agent agent search add" in str(status.content)
            assert TAVILY_KEY not in str(status.content) + transcript(app)
            assert key_input(app).has_focus and not key_input(app).value
            await pilot.press("escape", "escape")
            assert app._input.has_focus

    asyncio.run(scenario())


@pytest.mark.parametrize("command", ["/connect", "/provider"])
def test_provider_commands_complete_and_open_the_llm_tab(tmp_path: Path, command: str) -> None:
    app, _tools = make_app(tmp_path, {})

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app._input.text = command[:5]
            await pilot.pause()
            assert app._input.menu_open
            menu_text = str(app.query_one("#command-menu", Static).content)
            assert command in menu_text and "LLM and Web Search" in menu_text
            await pilot.press("tab")
            await pilot.pause()
            assert app._input.text == command

            await pilot.press("enter")
            await wait_until(lambda: bool(screen_query(app, "#provider-list")), pilot)
            assert "[LLM]" in str(app.screen.query_one("#connect-tabs", Static).content)
            await pilot.press("escape")
            await pilot.press("question_mark")
            await wait_until(lambda: bool(screen_query(app, "#help-screen")), pilot)
            help_text = "\n".join(
                str(widget.content) for widget in screen_query(app, "#help-screen Static")
            )
            assert command in help_text and "LLM and Web Search" in help_text
            assert "/search" not in help_text

    asyncio.run(scenario())


def test_search_changes_in_the_session_apply_to_the_next_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Provider changes apply to the same session's next WebSearch call."""
    server = LocalWeb()
    server.json_route(
        "/tavily",
        {
            "query": "latest ai news",
            "results": [
                {"url": "https://news.example/one", "title": "News", "content": "Snippet"}
            ],
        },
    )
    server.json_route(
        "/exa",
        {
            "requestId": "req_exa_1",
            "results": [
                {
                    "title": "Exa news",
                    "url": "https://exa.example/one",
                    "text": "Exa snippet",
                    "publishedDate": "2026-11-01T00:00:00.000Z",
                }
            ],
        },
    )
    monkeypatch.setattr(SEARCH_PROVIDERS["tavily"], "endpoint", server.url("/tavily"))
    monkeypatch.setattr(SEARCH_PROVIDERS["exa"], "endpoint", server.url("/exa"))
    app, tools = make_app(tmp_path, {})
    query = {"query": "latest ai news"}

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            before = tools.execute("WebSearch", query)
            assert before["error"]["code"] == "web_search_unconfigured"

            await open_search(app, pilot)
            await pilot.press("down", "enter")
            await add_key(pilot, app, TAVILY_KEY)
            await wait_until(lambda: "Saved the Tavily" in transcript(app), pilot)
            served = tools.execute("WebSearch", query)
            assert (served["ok"], served["data"]["provider"]) == (True, "tavily")
            assert served["data"]["results"] == [
                {"title": "News", "url": "https://news.example/one", "snippet": "Snippet"}
            ]

            await open_search(app, pilot)
            await pilot.press("down", "enter")
            await type_text(pilot, "unsaved-key")
            await pilot.press("ctrl+c", "ctrl+c")
            assert tools.execute("WebSearch", query)["data"]["provider"] == "tavily"
            assert server.seen("/tavily")[-1].headers["authorization"] == f"Bearer {TAVILY_KEY}"

            await open_search(app, pilot, "enter")
            await add_key(pilot, app, EXA_KEY)
            await wait_until(lambda: "Saved the Exa" in transcript(app), pilot)
            assert tools.execute("WebSearch", query)["data"]["provider"] == "tavily"

            await open_search(app, pilot, "d")
            await wait_until(lambda: "Default search provider: exa" in transcript(app), pilot)
            chosen = tools.execute("WebSearch", query)
            assert chosen["data"]["provider"] == "exa"
            assert chosen["data"]["results"] == [
                {
                    "title": "Exa news",
                    "url": "https://exa.example/one",
                    "snippet": "Exa snippet",
                    "published_date": "2026-11-01T00:00:00.000Z",
                }
            ]

            await open_search(app, pilot, "ctrl+x")
            removed = "Removed search provider 'exa'; the default is now tavily"
            await wait_until(lambda: removed in transcript(app), pilot)
            assert tools.execute("WebSearch", query)["data"]["provider"] == "tavily"

            text = transcript(app)
            assert TAVILY_KEY not in text and EXA_KEY not in text

    try:
        asyncio.run(scenario())
    finally:
        server.close()
    assert server.seen("/tavily")[0].headers["authorization"] == f"Bearer {TAVILY_KEY}"
    assert server.seen("/exa")[0].headers["authorization"] == f"Bearer {EXA_KEY}"


def test_tabs_keep_independent_drafts_and_focus_across_resize(tmp_path: Path) -> None:
    app, _tools = make_app(tmp_path, {})

    async def scenario() -> None:
        async with app.run_test(size=(126, 42)) as pilot:
            await pilot.pause()
            await open_search(app, pilot, "down", "enter")
            await type_text(pilot, "masked-draft")
            await pilot.press("shift+tab")
            assert app.screen.focused.id == "connect-tabs"
            await pilot.press("left")
            assert app.screen.focused.id == "provider-filter"
            await type_text(pilot, "kimi")
            await pilot.press("left")
            assert app.screen.focused.cursor_position == 3
            await pilot.press("down")
            options = app.screen.query_one("#provider-list", OptionList)
            selected = options.highlighted
            await pilot.press("tab", "right")
            await pilot.resize_terminal(40, 14)
            await pilot.pause()
            assert app.screen.outer_size == app.size
            tabs = app.screen.query_one("#connect-tabs", Static)
            hint = app.screen.query_one("#connect-switch-hint", Static)
            assert "[Web Search]" in str(tabs.content)
            assert tabs.region.bottom <= hint.region.y
            assert hint.region.height == 1
            assert key_input(app).has_focus and key_input(app).value == "masked-draft"
            assert key_input(app).region.bottom <= app.size.height
            await pilot.press("escape")
            assert app.screen.focused.highlighted == 1
            await pilot.press("left")
            assert app.screen.focused.value == "kimi"
            assert options.highlighted == selected
            await pilot.press("escape")
            assert app._input.has_focus
            assert not resolve_search_config_path().exists()
            assert "masked-draft" not in transcript(app)

    asyncio.run(scenario())
