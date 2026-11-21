"""Headless TUI tests for the built-in agent (plan §4).

The textual App is driven through ``app.run_test()`` with a fake session
factory injected into the constructor, so no model adapter and no network are
involved; the fake sessions yield real ``agent_loop`` event dataclasses. The
project tests run on plain pytest without an asyncio plugin, so every test
drives its async body with ``asyncio.run``.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

from textual.widgets import Markdown, Select, Static, TextArea

from snow_agent.core.agent_loop import (
    TextDelta,
    ToolCallFinished,
    ToolCallStarted,
    TurnCancelled,
    TurnFailed,
    TurnFinished,
)
from snow_agent.core.agent_models import ModelEntry
from snow_agent.core.agent_tools import WorkspaceTools
from snow_agent.entrypoints import tui


class WaitCancel:
    """Script step that blocks the fake turn until session.cancel()."""


class FakeTuiSession:
    """Scripted AgentSession stand-in; each entry of ``turns`` is one turn."""

    def __init__(self, entry: ModelEntry, turns: list[list[Any]]) -> None:
        self.entry = entry
        self.thinking: Any = None
        self.turns = [list(turn) for turn in turns]
        self.turn_texts: list[str] = []
        self.cancel_requested = False
        self._cancel_event = asyncio.Event()
        self.running = False

    def switch_model(self, entry: ModelEntry, *, thinking: Any = None) -> None:
        self.entry = entry
        self.thinking = thinking

    async def run_turn(self, user_text: str, api_key: str) -> Any:
        self.running = True
        try:
            self.turn_texts.append(user_text)
            script = self.turns.pop(0)
            for step in script:
                if isinstance(step, WaitCancel):
                    await self._cancel_event.wait()
                    continue
                yield step
        finally:
            self.running = False

    def cancel(self) -> None:
        self.cancel_requested = True
        self._cancel_event.set()


def make_entries(tmp_path: Path) -> tuple[ModelEntry, ModelEntry]:
    """Two model entries sharing one fake key file."""
    key = tmp_path / "k.env"
    key.write_text("fake-tui-key\n", encoding="utf-8")
    first = ModelEntry(
        id="gpt-6-luna",
        provider="openai",
        protocol="openai",
        base_url="https://api.example.com/v1",
        model="gpt-6-luna",
        api_key_path=key,
    )
    second = ModelEntry(
        id="MiniMax-M3.1-flash",
        provider="minimax",
        protocol="anthropic",
        base_url="https://api.minimaxi.com/anthropic",
        model="MiniMax-M3.1-flash",
        api_key_path=key,
    )
    return first, second


def make_app(
    tmp_path: Path,
    sessions: dict[str, FakeTuiSession],
    first: ModelEntry,
    second: ModelEntry,
) -> Any:
    """The real TUI App with the fake session factory injected."""
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    return tui.AgentTuiApp(
        entries=(first, second),
        entry=first,
        tools=WorkspaceTools(workspace, sensitive_paths=[first.api_key_path]),
        workspace=workspace,
        session_factory=lambda entry, tools, thinking=None: sessions[entry.id],
    )


async def wait_until(predicate: Any, pilot: Any, timeout: float = 5.0) -> None:
    """Spin the app loop until ``predicate`` holds or the timeout hits."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await pilot.pause()
    raise AssertionError("condition not met before timeout")


def static_texts(app: Any, selector: str) -> list[str]:
    return [str(widget.content) for widget in app.query(selector)]


# ---- launch guards ------------------------------------------------------------------


def test_launch_non_tty_returns_1_with_error(capsys) -> None:
    code = tui.launch([])
    captured = capsys.readouterr()
    assert code == 1
    assert "agent_chat_not_interactive" in captured.err
    assert "agent run" in captured.err


# ---- app lifecycle ------------------------------------------------------------------


def test_app_builds_with_fake_factory_and_header(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    sessions = {first.id: FakeTuiSession(first, [])}
    app = make_app(tmp_path, sessions, first, second)

    async def scenario() -> None:
        async with app.run_test() as pilot:
            await pilot.pause()
            header = str(app.query_one("#header", Static).content)
            assert "gpt-6-luna" in header
            assert "openai" in header
            assert str(tmp_path / "ws") in header
            select = app.query_one("#model-select", Select)
            assert select.value == "gpt-6-luna"
            assert app.turn_running is False
            assert app.session is sessions[first.id]

    asyncio.run(scenario())


def test_turn_streams_into_markdown_and_files_summary(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [[TextDelta("Hel"), TextDelta("lo"), TurnFinished("Hello", ("out.md",))]],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test() as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.text = "hello task"
            await pilot.press("ctrl+j")
            await wait_until(lambda: not app.turn_running, pilot)
            assert session.turn_texts == ["hello task"]
            assert any("Hello" in m.source for m in app.query(Markdown))
            assert any("hello task" in text for text in static_texts(app, ".user-msg"))
            assert any("files: out.md" in text for text in static_texts(app, ".note"))
            # The input is immediately usable again.
            assert box.read_only is False
            assert app.query_one("#model-select", Select).disabled is False

    asyncio.run(scenario())


def test_tool_events_and_turn_failed_render_next_steps(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [
                ToolCallStarted(name="Glob", call_id="c1"),
                ToolCallFinished(
                    name="Glob", call_id="c1", ok=False, error_code="path_not_allowed"
                ),
                TurnFailed(
                    "model_auth_failed",
                    "The endpoint rejected the credentials.",
                    ("Check the key file.",),
                    created_files=("a.md",),
                ),
            ]
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test() as pilot:
            await pilot.pause()
            app.query_one("#input", TextArea).text = "task"
            await pilot.press("ctrl+j")
            await wait_until(lambda: not app.turn_running, pilot)
            activities = static_texts(app, ".activity")
            assert any("→ Glob" in text for text in activities)
            assert any("→ Glob failed (path_not_allowed)" in text for text in activities)
            errors = static_texts(app, ".error")
            assert any(
                "error[model_auth_failed]" in text and "Check the key file." in text
                for text in errors
            )
            assert any("files: a.md" in text for text in static_texts(app, ".note"))

    asyncio.run(scenario())


def test_cancel_re_enables_input_and_session_is_reused(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(
        first,
        [
            [TextDelta("part"), WaitCancel(), TurnCancelled(created_files=())],
            [TurnFinished("second answer", ())],
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test() as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.text = "first"
            await pilot.press("ctrl+j")
            await wait_until(lambda: app.turn_running, pilot)
            assert app.query_one("#model-select", Select).disabled is True

            await pilot.press("ctrl+c")  # cancels the running turn
            await wait_until(lambda: not app.turn_running, pilot)
            assert session.cancel_requested is True
            assert any("turn cancelled." in text for text in static_texts(app, ".note"))
            assert box.read_only is False
            assert app.query_one("#model-select", Select).disabled is False

            # The next turn keeps the same conversation session.
            assert app.session is session
            box.text = "follow-up"
            await pilot.press("ctrl+j")
            await wait_until(lambda: not app.turn_running, pilot)
            assert session.turn_texts == ["first", "follow-up"]
            assert any("second answer" in m.source for m in app.query(Markdown))

    asyncio.run(scenario())


def test_model_switch_while_idle_keeps_conversation(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    shared_session = FakeTuiSession(
        first,
        [
            [TurnFinished("answer one", ())],
            [TurnFinished("answer two quoting answer one", ())],
        ],
    )
    sessions = {
        first.id: shared_session,
        second.id: shared_session,
    }
    app = make_app(tmp_path, sessions, first, second)

    async def scenario() -> None:
        async with app.run_test() as pilot:
            await pilot.pause()
            app.query_one("#input", TextArea).text = "first turn"
            await pilot.press("ctrl+j")
            await wait_until(lambda: not app.turn_running, pilot)
            assert any("answer one" in m.source for m in app.query(Markdown))

            select = app.query_one("#model-select", Select)
            select.value = second.id  # switch while idle
            await wait_until(lambda: app.current_entry.id == second.id, pilot)
            assert app.session is shared_session
            assert shared_session.entry == second
            header = str(app.query_one("#header", Static).content)
            assert "MiniMax-M3.1-flash" in header and "minimax" in header
            # The prior conversation remains on screen and no 'new conversation' notice appears.
            assert any("answer one" in m.source for m in app.query(Markdown))
            notes = static_texts(app, ".note")
            assert any("Switched to MiniMax-M3.1-flash." in text for text in notes)
            assert not any("new conversation" in text for text in notes)

            # Follow-up turn continues the same session.
            app.query_one("#input", TextArea).text = "follow-up after switch"
            await pilot.press("ctrl+j")
            await wait_until(lambda: not app.turn_running, pilot)
            assert shared_session.turn_texts == ["first turn", "follow-up after switch"]
            assert any("answer two quoting answer one" in m.source for m in app.query(Markdown))

    asyncio.run(scenario())


def test_model_switch_while_running_is_refused(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [[WaitCancel(), TurnCancelled(created_files=())]])
    sessions = {first.id: session, second.id: FakeTuiSession(second, [])}
    app = make_app(tmp_path, sessions, first, second)

    async def scenario() -> None:
        async with app.run_test() as pilot:
            await pilot.pause()
            app.query_one("#input", TextArea).text = "long task"
            await pilot.press("ctrl+j")
            await wait_until(lambda: app.turn_running, pilot)
            select = app.query_one("#model-select", Select)
            assert select.disabled is True  # the menu is disabled while running
            select.value = second.id  # even a forced change is refused
            await pilot.pause()
            assert app.current_entry.id == first.id
            assert app.session is session
            assert any(
                "before switching models" in text for text in static_texts(app, ".note")
            )
            await pilot.press("ctrl+c")
            await wait_until(lambda: not app.turn_running, pilot)
            assert app.current_entry.id == first.id

    asyncio.run(scenario())


# ---- slash commands ----------------------------------------------------------------


def make_grouped_entries(tmp_path: Path) -> tuple[ModelEntry, ModelEntry]:
    """One flat entry plus one provider entry carrying reasoning options."""
    key = tmp_path / "k.env"
    key.write_text("fake-tui-key\n", encoding="utf-8")
    flat = ModelEntry(
        id="gpt-6-luna",
        provider="openai",
        protocol="openai",
        base_url="https://api.example.com/v1",
        model="gpt-6-luna",
        api_key_path=key,
    )
    zhipu = ModelEntry(
        id="zhipu/glm-4.7",
        provider="zhipu",
        protocol="openai",
        base_url="https://open.bigmodel.cn/api/paas/v4",
        model="glm-4.7",
        api_key_path=key,
        provider_name="Zhipu GLM",
        reasoning=True,
        reasoning_options=({"type": "effort", "values": ["low", "high"]},),
    )
    return flat, zhipu


def make_grouped_app(
    tmp_path: Path, sessions: dict[str, FakeTuiSession], first: ModelEntry, second: ModelEntry
) -> Any:
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    return tui.AgentTuiApp(
        entries=(first, second),
        entry=first,
        tools=WorkspaceTools(workspace),
        workspace=workspace,
        session_factory=lambda entry, tools, thinking=None: sessions[entry.id],
    )


async def focus_and_enter(pilot: Any, option_list: Any) -> None:
    """Wait until the option list holds focus, then press enter."""
    await wait_until(lambda: option_list.has_focus, pilot)
    await pilot.press("enter")


async def press_button(app: Any, widget_id: str) -> None:
    """Programmatically press a wizard button (layout-height independent)."""
    from textual.widgets import Button

    app.query_one(f"#{widget_id}", Button).press()


def screen_query(app: Any, selector: str) -> Any:
    """Query the active screen only: modal pickers live outside App.query."""
    return app.screen.query(selector)


async def open_model_picker(pilot: Any, app: Any) -> Any:
    from textual.widgets import OptionList

    app.query_one("#input", TextArea).text = "/model"
    await pilot.press("ctrl+j")
    await wait_until(lambda: bool(screen_query(app, "#model-picker-options")), pilot)
    return app.screen.query_one("#model-picker-options", OptionList)


def test_slash_help_posts_command_overview(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test() as pilot:
            await pilot.pause()
            app.query_one("#input", TextArea).text = "/help"
            await pilot.press("ctrl+j")
            await wait_until(
                lambda: any("/model" in text for text in static_texts(app, ".note")), pilot
            )
            assert session.turn_texts == []  # no model request happened

    asyncio.run(scenario())


def test_unknown_slash_input_is_sent_as_body_text(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [[TurnFinished("answer", ())]])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test() as pilot:
            await pilot.pause()
            app.query_one("#input", TextArea).text = "/foo bar"
            await pilot.press("ctrl+j")
            await wait_until(lambda: not app.turn_running, pilot)
            assert session.turn_texts == ["/foo bar"]

    asyncio.run(scenario())


def test_model_picker_groups_by_provider_and_switches(tmp_path: Path) -> None:
    first, second = make_grouped_entries(tmp_path)
    sessions = {
        first.id: FakeTuiSession(first, []),
        second.id: FakeTuiSession(second, []),
    }
    app = make_grouped_app(tmp_path, sessions, first, second)

    async def scenario() -> None:
        async with app.run_test() as pilot:
            await pilot.pause()
            picker = await open_model_picker(pilot, app)
            prompts = [str(option.prompt) for option in picker.options]
            assert "── Zhipu GLM ──" in prompts
            assert "── openai ──" in prompts
            assert any("zhipu/glm-4.7" in prompt for prompt in prompts)
            # Highlight the zhipu model (below its separator) and select it.
            zhipu_index = next(
                index
                for index, option in enumerate(picker.options)
                if option.id == "zhipu/glm-4.7"
            )
            picker.highlighted = zhipu_index
            await focus_and_enter(pilot, picker)
            # The zhipu entry has reasoning options: the thinking picker shows.
            await wait_until(
                lambda: bool(screen_query(app, "#thinking-picker-options")), pilot
            )
            from textual.widgets import OptionList

            thinking_list = app.screen.query_one("#thinking-picker-options", OptionList)
            thinking_prompts = [str(option.prompt) for option in thinking_list.options]
            assert thinking_prompts[0] == "provider default"
            assert "thinking: high" in thinking_prompts
            thinking_list.highlighted = thinking_prompts.index("thinking: high")
            await focus_and_enter(pilot, thinking_list)
            await wait_until(lambda: app.current_entry.id == "zhipu/glm-4.7", pilot)
            assert app.current_thinking is not None
            assert app.current_thinking.effort == "high"
            header = str(app.query_one("#header", Static).content)
            assert "thinking: high" in header
            assert app.session is sessions[first.id]
            assert app.session.entry == second
            notes = static_texts(app, ".note")
            assert any(
                "Switched to zhipu/glm-4.7 (thinking: high)." in text for text in notes
            )
            assert not any("new conversation" in text for text in notes)

    asyncio.run(scenario())


def test_model_picker_without_reasoning_options_switches_directly(tmp_path: Path) -> None:
    first, second = make_grouped_entries(tmp_path)
    sessions = {first.id: FakeTuiSession(first, []), second.id: FakeTuiSession(second, [])}
    app = make_grouped_app(tmp_path, sessions, second, first)
    app_query_entry = first

    async def scenario() -> None:
        async with app.run_test() as pilot:
            await pilot.pause()
            picker = await open_model_picker(pilot, app)
            flat_index = next(
                index
                for index, option in enumerate(picker.options)
                if option.id == app_query_entry.id
            )
            picker.highlighted = flat_index
            await focus_and_enter(pilot, picker)
            await wait_until(lambda: app.current_entry.id == app_query_entry.id, pilot)
            assert app.current_thinking is None
            # No thinking picker was pushed for an entry without options.
            assert not screen_query(app, "#thinking-picker-options")

    asyncio.run(scenario())


def test_model_picker_escape_cancels_switch(tmp_path: Path) -> None:
    first, second = make_grouped_entries(tmp_path)
    sessions = {first.id: FakeTuiSession(first, []), second.id: FakeTuiSession(second, [])}
    app = make_grouped_app(tmp_path, sessions, first, second)

    async def scenario() -> None:
        async with app.run_test() as pilot:
            await pilot.pause()
            await open_model_picker(pilot, app)
            await pilot.press("escape")
            await wait_until(lambda: not screen_query(app, "#model-picker-options"), pilot)
            assert app.current_entry.id == first.id

    asyncio.run(scenario())


def test_model_slash_with_unknown_id_reports_error(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    app = make_app(tmp_path, {first.id: FakeTuiSession(first, [])}, first, second)

    async def scenario() -> None:
        async with app.run_test() as pilot:
            await pilot.pause()
            app.query_one("#input", TextArea).text = "/model does-not-exist"
            await pilot.press("ctrl+j")
            await wait_until(
                lambda: any("does-not-exist" in text for text in static_texts(app, ".error")),
                pilot,
            )
            assert app.current_entry.id == first.id

    asyncio.run(scenario())


# ---- provider setup wizard ----------------------------------------------------------


def _mini_catalog() -> Any:
    from snow_agent.core.provider_catalog import ProviderCatalog

    return ProviderCatalog(
        {
            "zhipu": {
                "name": "Zhipu GLM",
                "api": "https://open.bigmodel.cn/api/paas/v4",
                "env": ["ZHIPUAI_API_KEY"],
                "models": {
                    "glm-4.7": {
                        "name": "GLM-4.7",
                        "reasoning": True,
                        "reasoning_options": [
                            {"type": "effort", "values": ["low", "high"]}
                        ],
                    }
                },
            }
        }
    )


def _discovered() -> Any:
    from snow_agent.core.provider_models import DiscoveredModel

    return [
        DiscoveredModel(
            id="glm-4.6", name=None, reasoning=False, reasoning_options=(), source="endpoint"
        ),
        DiscoveredModel(
            id="glm-4.7",
            name="GLM-4.7",
            reasoning=True,
            reasoning_options=({"type": "effort", "values": ["low", "high"]},),
            source="endpoint",
        ),
    ]


def test_setup_wizard_saves_provider_and_models(tmp_path: Path) -> None:
    from snow_agent.core.agent_models import load_models_config, read_api_key
    from snow_agent.core.provider_models import DiscoveredModel

    config_path = tmp_path / "cfg" / "models.yaml"

    async def lister(**kwargs: Any) -> list[DiscoveredModel]:
        return _discovered()

    app = tui.ProviderSetupApp(
        config_path=config_path,
        catalog_loader=_mini_catalog,
        model_lister=lister,
        saver=tui._default_provider_saver,
    )

    async def scenario() -> None:
        async with app.run_test() as pilot:
            from textual.widgets import OptionList

            await wait_until(lambda: bool(app.query("#provider-list")), pilot)
            picker = app.query_one("#provider-list", OptionList)
            prompts = [str(option.prompt) for option in picker.options]
            assert prompts[0].startswith("Custom endpoint")
            assert any("Zhipu GLM (zhipu)" in prompt for prompt in prompts)
            picker.highlighted = next(
                index
                for index, option in enumerate(picker.options)
                if option.id == "zhipu"
            )
            await focus_and_enter(pilot, picker)
            await wait_until(lambda: bool(app.query("#base-url")), pilot)
            from textual.widgets import Input

            assert app.query_one("#base-url", Input).value == (
                "https://open.bigmodel.cn/api/paas/v4"
            )
            app.query_one("#api-key", Input).value = "wizard-key-1"
            await press_button(app, "fetch-models")
            await wait_until(lambda: bool(app.query("#model-list")), pilot)
            models = app.query_one("#model-list", OptionList)
            assert [str(option.prompt) for option in models.options] == [
                "glm-4.6",
                "glm-4.7  · thinking",
            ]
            models.highlighted = next(
                index
                for index, option in enumerate(models.options)
                if option.id == "glm-4.7"
            )
            await focus_and_enter(pilot, models)
            from textual.widgets import Button

            save = app.query_one("#save-provider", Button)
            await wait_until(lambda: not save.disabled, pilot)
            await press_button(app, "save-provider")
            await wait_until(lambda: app.result is not None, pilot)

    asyncio.run(scenario())
    assert app.result == config_path
    config = load_models_config(config_path)
    assert [entry.id for entry in config.entries] == ["zhipu/glm-4.6", "zhipu/glm-4.7"]
    assert config.default_id == "zhipu/glm-4.7"
    assert read_api_key(config.entries[0]) == "wizard-key-1"
    assert config.entries[1].reasoning is True
    assert config.entries[1].reasoning_options == (
        {"type": "effort", "values": ["low", "high"]},
    )


def test_setup_wizard_fetch_failure_then_retry(tmp_path: Path) -> None:
    from snow_agent.core.errors import SnowError
    from snow_agent.core.provider_models import DiscoveredModel

    config_path = tmp_path / "models.yaml"
    calls: list[int] = []

    async def lister(**kwargs: Any) -> list[DiscoveredModel]:
        calls.append(1)
        if len(calls) == 1:
            raise SnowError(
                "model_auth_failed",
                "The endpoint rejected the credentials while listing models (HTTP 401).",
                next_steps=("Check the API key and base URL, then retry the fetch.",),
            )
        return _discovered()

    app = tui.ProviderSetupApp(
        config_path=config_path,
        catalog_loader=_mini_catalog,
        model_lister=lister,
        saver=tui._default_provider_saver,
    )

    async def scenario() -> None:
        async with app.run_test() as pilot:
            from textual.widgets import Input, OptionList

            await wait_until(lambda: bool(app.query("#provider-list")), pilot)
            picker = app.query_one("#provider-list", OptionList)
            picker.highlighted = next(
                index
                for index, option in enumerate(picker.options)
                if option.id == "zhipu"
            )
            await focus_and_enter(pilot, picker)
            await wait_until(lambda: bool(app.query("#fetch-models")), pilot)
            app.query_one("#api-key", Input).value = "wizard-key-1"
            await press_button(app, "fetch-models")
            await wait_until(
                lambda: "model_auth_failed" in app.query_one("#cred-status", Static).content,
                pilot,
            )
            await press_button(app, "fetch-models")
            await wait_until(lambda: bool(app.query("#model-list")), pilot)

    asyncio.run(scenario())
    assert len(calls) == 2


def test_setup_wizard_catalog_failure_shows_retry(tmp_path: Path) -> None:
    from snow_agent.core.errors import SnowError

    def broken_loader() -> Any:
        raise SnowError(
            "provider_catalog_unavailable",
            "The provider catalog could not be downloaded.",
            next_steps=("Retry.",),
        )

    app = tui.ProviderSetupApp(
        config_path=tmp_path / "models.yaml",
        catalog_loader=broken_loader,
        model_lister=_unused_lister,
        saver=tui._default_provider_saver,
    )

    async def scenario() -> None:
        async with app.run_test() as pilot:
            await wait_until(
                lambda: "provider_catalog_unavailable"
                in app.query_one("#catalog-status", Static).content,
                pilot,
            )
            assert app.query("#retry-catalog")

    asyncio.run(scenario())


async def _unused_lister(**kwargs: Any) -> list[Any]:
    return []


def test_setup_wizard_and_model_picker_tolerate_corrupted_catalog(
    tmp_path: Path,
) -> None:
    """Acceptance #4: wizard and /model work when catalog has missing/corrupted fields."""
    from snow_agent.core.agent_models import load_models_config
    from snow_agent.core.provider_catalog import ProviderCatalog
    from snow_agent.core.provider_models import DiscoveredModel

    corrupted_catalog = ProviderCatalog(
        {
            "broken/id": {"name": "Broken", "api": "https://api.example.com/v1"},
            "bad-url": {"name": "Bad URL", "api": "ftp://nope"},
            "zhipu": {
                "name": ["Not a string"],  # degrades to 'zhipu'
                "api": "https://open.bigmodel.cn/api/paas/v4",
                "env": 12345,
                "models": {
                    "glm-degraded": {
                        "name": {"bad": 1},
                        "reasoning": True,
                        "reasoning_options": [
                            {"type": "effort", "values": 999},  # bad type
                            {"type": "unknown_kind"},
                        ],
                    },
                    "glm-healthy": {
                        "name": "GLM Healthy",
                        "reasoning": True,
                        "reasoning_options": [
                            {"type": "effort", "values": ["low", "high"]}
                        ],
                    },
                },
            },
        }
    )

    config_path = tmp_path / "cfg" / "models.yaml"

    async def lister(**kwargs: Any) -> list[DiscoveredModel]:
        catalog_models = kwargs.get("catalog_models") or ()
        return [
            DiscoveredModel(
                id=m.id,
                name=m.name,
                reasoning=m.reasoning,
                reasoning_options=m.reasoning_options,
                source="catalog",
            )
            for m in catalog_models
        ]

    wizard = tui.ProviderSetupApp(
        config_path=config_path,
        catalog_loader=lambda: corrupted_catalog,
        model_lister=lister,
        saver=tui._default_provider_saver,
    )

    async def run_wizard() -> None:
        async with wizard.run_test() as pilot:
            from textual.widgets import Button, Input, OptionList

            await wait_until(lambda: bool(wizard.query("#provider-list")), pilot)
            picker = wizard.query_one("#provider-list", OptionList)
            option_ids = [opt.id for opt in picker.options]
            # Broken providers were skipped; zhipu survived with degraded name.
            assert option_ids == ["__custom__", "zhipu"]
            picker.highlighted = 1
            await focus_and_enter(pilot, picker)
            await wait_until(lambda: bool(wizard.query("#api-key")), pilot)
            wizard.query_one("#api-key", Input).value = "wizard-key-corrupt"
            await press_button(wizard, "fetch-models")
            await wait_until(lambda: bool(wizard.query("#model-list")), pilot)
            models_list = wizard.query_one("#model-list", OptionList)
            prompts = [str(opt.prompt) for opt in models_list.options]
            # glm-degraded degraded to no-thinking; glm-healthy kept thinking.
            assert prompts == ["glm-degraded", "glm-healthy  · thinking"]
            models_list.highlighted = 0
            await focus_and_enter(pilot, models_list)
            save = wizard.query_one("#save-provider", Button)
            await wait_until(lambda: not save.disabled, pilot)
            await press_button(wizard, "save-provider")
            await wait_until(lambda: wizard.result is not None, pilot)

    asyncio.run(run_wizard())
    config = load_models_config(config_path)
    assert [e.id for e in config.entries] == ["zhipu/glm-degraded", "zhipu/glm-healthy"]
    assert config.entries[0].reasoning is False
    assert config.entries[0].reasoning_options == ()

    # Now drive AgentTuiApp /model on the saved entries: switching to degraded
    # model skips thinking picker and does not crash.
    degraded_entry, healthy_entry = config.entries
    session = FakeTuiSession(healthy_entry, [])
    chat_app = tui.AgentTuiApp(
        entries=config.entries,
        entry=healthy_entry,
        tools=WorkspaceTools(tmp_path),
        workspace=tmp_path,
        session_factory=lambda entry, tools, thinking=None: session,
    )

    async def run_chat() -> None:
        async with chat_app.run_test() as pilot:
            await pilot.pause()
            picker = await open_model_picker(pilot, chat_app)
            idx = next(
                i
                for i, opt in enumerate(picker.options)
                if opt.id == "zhipu/glm-degraded"
            )
            picker.highlighted = idx
            await focus_and_enter(pilot, picker)
            await wait_until(
                lambda: chat_app.current_entry.id == "zhipu/glm-degraded", pilot
            )
            assert chat_app.current_thinking is None

    asyncio.run(run_chat())

