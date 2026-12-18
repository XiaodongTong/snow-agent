"""``/search`` in the chat: pick, add, default and remove WebSearch providers.

Drives the real chat App with pilot. The app runs on the real composite
tool set, so the same session can be asked to search right after ``/search
add`` and its file tools can be pointed at the stored credential. The
provider endpoint is routed to the loopback server in ``tests/_web_harness.py``.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from textual.widgets import Input, OptionList, Static

from _agent_tui_harness import (
    FakeTuiSession,
    WaitCancel,
    assert_inline_card,
    make_entries,
    screen_query,
    transcript,
    transcript_lines,
    type_text,
    wait_until,
)
from _web_harness import LocalWeb
from snow_agent.core.agent_capability_tools import AgentTools
from snow_agent.core.agent_loop import TurnCancelled
from snow_agent.core.search_config import resolve_search_config_path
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
        **collaborators,
    )
    app.created_sessions = created
    return app, tools


async def run_command(app: Any, pilot: Any, text: str) -> None:
    app._input.text = text
    await pilot.pause()
    await pilot.press("enter")
    await pilot.pause()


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
            await run_command(app, pilot, "/search")
            assert_inline_card(app)
            rows = picker_rows(app)
            assert any("Exa" in line and "Not configured" in line for line in rows)
            assert any("Tavily" in line and "Not configured" in line for line in rows)
            assert app._input.text == ""
            await pilot.press("down", "enter")
            assert key_input(app).has_focus
            await add_key(pilot, app, TAVILY_KEY)
            await wait_until(lambda: "Saved the Tavily" in transcript(app), pilot)
            assert len(app.screen_stack) == 1 and app._input.has_focus

            await run_command(app, pilot, "/search")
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


def test_search_add_reads_the_key_behind_a_mask_and_never_prints_it(tmp_path: Path) -> None:
    app, tools = make_app(tmp_path, {})

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await run_command(app, pilot, "/search add tavily")
            await wait_until(lambda: bool(screen_query(app, "#search-key-input")), pilot)
            assert_inline_card(app)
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
            read_back = tools.execute("Read", {"file_path": "config/search.yaml"})
            assert read_back["ok"] is True

    asyncio.run(scenario())


def test_search_add_cancel_leaves_no_config_file(tmp_path: Path) -> None:
    """Cancelling the modal saves nothing and keeps the session untouched."""
    app, tools = make_app(tmp_path, {})

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            assert tools.execute("Read", {"file_path": "config/search.yaml"})["error"]["code"] == (
                "not_found"
            )
            await run_command(app, pilot, "/search add exa")
            await wait_until(lambda: bool(screen_query(app, "#search-key-input")), pilot)
            await pilot.press("escape")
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
            await run_command(app, pilot, "/search add exa")
            await wait_until(lambda: bool(screen_query(app, "#search-key-input")), pilot)
            await pilot.press("enter")  # empty key: stays on the modal and says why
            await pilot.pause()
            assert len(app.screen_stack) == 2
            status = app.screen.query_one("#search-key-status", Static)
            assert "Enter the API key" in str(status.content)
            await type_text(pilot, EXA_KEY)
            await pilot.press("escape")
            await pilot.pause()
            assert len(app.screen_stack) == 1
            assert not resolve_search_config_path().exists()
            assert EXA_KEY not in transcript(app)

    asyncio.run(scenario())


def test_search_reports_unknown_operations_and_providers(tmp_path: Path) -> None:
    app, _tools = make_app(tmp_path, {})

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            for command, expected in (
                ("/search bogus tavily", "unknown operation 'bogus'"),
                ("/search add", "name a provider id"),
                ("/search add nosuch", "no search provider 'nosuch'"),
                ("/search default exa", "error[search_provider_not_configured]"),
                ("/search remove exa", "error[search_provider_not_configured]"),
            ):
                await run_command(app, pilot, command)
                await wait_until(lambda expected=expected: expected in transcript(app), pilot)
            assert len(app.screen_stack) == 1  # no modal opened for any of them
            lines = transcript_lines(app)
            assert any("supported: exa, tavily" in line for line in lines)

    asyncio.run(scenario())


def test_search_full_loop_adds_both_sets_the_default_and_removes(tmp_path: Path) -> None:
    app, _tools = make_app(tmp_path, {})

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await run_command(app, pilot, "/search add tavily")
            await wait_until(lambda: bool(screen_query(app, "#search-key-input")), pilot)
            await add_key(pilot, app, TAVILY_KEY)
            await wait_until(lambda: "Saved the Tavily" in transcript(app), pilot)

            await run_command(app, pilot, "/search add exa")
            await wait_until(lambda: bool(screen_query(app, "#search-key-input")), pilot)
            await add_key(pilot, app, EXA_KEY)
            await wait_until(lambda: "Saved the Exa" in transcript(app), pilot)
            assert "Saved the Exa search credential; WebSearch uses it from now on." in transcript(
                app
            )  # exa is not the default, so the note does not say so

            await run_command(app, pilot, "/search")
            rows = picker_rows(app)
            exa = next(line for line in rows if "Exa" in line)
            tavily = next(line for line in rows if "Tavily" in line)
            assert exa.index("Configured") == tavily.index("Configured")
            assert tavily.endswith("Configured · Default")
            await pilot.press("escape")

            await run_command(app, pilot, "/search default exa")
            await wait_until(lambda: "Default search provider: exa" in transcript(app), pilot)

            await run_command(app, pilot, "/search remove exa")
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

            await type_text(pilot, "/search add tavily")
            await pilot.press("enter")
            await wait_until(
                lambda: "Finish or cancel the current turn" in transcript(app), pilot
            )
            assert len(app.screen_stack) == 1  # no modal opened
            assert app._input.text == "/search add tavily"  # the draft stays for later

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
            await run_command(app, pilot, "/search add tavily")
            await wait_until(lambda: bool(screen_query(app, "#search-key-input")), pilot)
            await add_key(pilot, app, TAVILY_KEY)
            await wait_until(
                lambda: "/search add: error[search_config_invalid]" in transcript(app), pilot
            )
            text = transcript(app)
            assert "snow-agent agent search add" in text  # the recovery step
            assert TAVILY_KEY not in text
            assert len(app.screen_stack) == 1

    asyncio.run(scenario())


def test_search_command_is_in_the_menu_and_the_help(tmp_path: Path) -> None:
    app, _tools = make_app(tmp_path, {})

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app._input.text = "/sea"
            await pilot.pause()
            assert app._input.menu_open
            menu_text = str(app.query_one("#command-menu", Static).content)
            assert "/search" in menu_text and "pick a search provider" in menu_text
            await pilot.press("tab")
            await pilot.pause()
            assert app._input.text == "/search "

            await pilot.press("ctrl+u")  # clear the draft
            await pilot.press("question_mark")
            await wait_until(lambda: bool(screen_query(app, "#help-screen")), pilot)
            help_text = "\n".join(
                str(widget.content) for widget in screen_query(app, "#help-screen Static")
            )
            assert "/search [add|default|remove ID]" in help_text
            assert "add or replace its key" in help_text

    asyncio.run(scenario())


def test_search_changes_in_the_session_apply_to_the_next_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """/search add, /search default and /search remove drive the same session's
    next WebSearch call: no restart."""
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

            async def add(provider_id: str, key: str, label: str) -> None:
                await run_command(app, pilot, f"/search add {provider_id}")
                await wait_until(lambda: bool(screen_query(app, "#search-key-input")), pilot)
                await add_key(pilot, app, key)
                await wait_until(lambda: f"Saved the {label}" in transcript(app), pilot)

            await run_command(app, pilot, "/search")
            await pilot.press("down", "enter")
            await add_key(pilot, app, TAVILY_KEY)
            await wait_until(lambda: "Saved the Tavily" in transcript(app), pilot)
            served = tools.execute("WebSearch", query)
            assert (served["ok"], served["data"]["provider"]) == (True, "tavily")
            assert served["data"]["results"] == [
                {"title": "News", "url": "https://news.example/one", "snippet": "Snippet"}
            ]

            await run_command(app, pilot, "/search")
            await pilot.press("down", "enter")
            await type_text(pilot, "unsaved-key")
            await pilot.press("ctrl+c", "ctrl+c")
            assert tools.execute("WebSearch", query)["data"]["provider"] == "tavily"
            assert server.seen("/tavily")[-1].headers["authorization"] == f"Bearer {TAVILY_KEY}"

            await add("exa", EXA_KEY, "Exa")  # a second provider leaves the default alone
            assert tools.execute("WebSearch", query)["data"]["provider"] == "tavily"

            await run_command(app, pilot, "/search default exa")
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

            await run_command(app, pilot, "/search remove exa")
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
