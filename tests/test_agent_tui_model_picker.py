"""Model and thinking modals with a fake AgentSession."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml
from textual.widgets import Input, OptionList, Static, TextArea

from _agent_tui_harness import (
    FakeTuiSession,
    assert_inline_card,
    banner_count,
    focus_and_enter,
    isolated_models_path,
    make_grouped_app,
    make_grouped_entries,
    open_model_picker,
    pick_highlighted,
    screen_query,
    transcript,
    transcript_lines,
    type_text,
    wait_until,
)
from snow_agent.core.agent_loop import TurnFinished
from snow_agent.core.agent_models import ModelEntry, ThinkingChoice
from snow_agent.core.agent_session_store import SessionStore
from snow_agent.core.agent_tools import WorkspaceTools
from snow_agent.core.errors import SnowError
from snow_agent.core.model_messages import NeutralMessage, TextPart
from snow_agent.entrypoints import tui

pytestmark = pytest.mark.usefixtures("snow_config")


def _use_models(*models: str) -> None:
    store = SessionStore()
    for model in models:
        store.commit_turn(
            session_id="s-" + "1" * 16,
            cwd="/test",
            model_id=model,
            thinking=None,
            user_text="question",
            reply="reply",
            files=[],
            delta_messages=[
                NeutralMessage("user", (TextPart(text="question"),)),
                NeutralMessage("assistant", (TextPart(text="reply"),)),
            ],
        )


def test_menu_enter_executes_with_argument(tmp_path: Path) -> None:
    """Typing '/model zhipu/glm-4.7' with the menu open switches directly."""
    first, second = make_grouped_entries(tmp_path)
    app = make_grouped_app(
        tmp_path,
        {first.id: FakeTuiSession(first, []), second.id: FakeTuiSession(second, [])},
        first,
        second,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#input", TextArea)
            box.focus()
            await pilot.pause()
            await type_text(pilot, "/model zhipu/glm-4.7")
            await pilot.pause()
            assert app._input.menu_open  # the menu is visible during typing
            await pilot.press("enter")
            for _ in range(50):
                await pilot.pause()
                if screen_query(app, "#thinking-picker-options"):
                    break
            # the argument is honoured: the thinking page for that model opens
            assert screen_query(app, "#thinking-picker-options")

    asyncio.run(scenario())



def test_model_picker_search_and_current_marking(tmp_path: Path) -> None:
    first, second = make_grouped_entries(tmp_path)
    _use_models(first.id, second.id, first.id)
    first = replace(first, context_window=128_000)
    second = replace(second, context_window=200_000)
    app = make_grouped_app(
        tmp_path,
        {first.id: FakeTuiSession(first, []), second.id: FakeTuiSession(second, [])},
        first,
        second,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            picker = await open_model_picker(pilot, app)
            search = app.screen.query_one("#picker-search", Input)
            assert search.has_focus  # typing filters immediately
            prompts = [str(option.prompt) for option in picker.options]
            tabs = app.screen.query_one("#model-tabs", Static)
            assert "[Favorites]   openai   Zhipu GLM" in str(tabs.content)
            assert all(not row.disabled for row in picker.options)
            active, other = (row for row in prompts if "ctx" in row)
            assert active.startswith("❯ gpt-6-luna") and "Current" in active
            assert other.startswith("  glm-4.7") and "Thinking" in other
            assert "zhipu/" not in other
            assert active.index("128,000 ctx") == other.index("200,000 ctx")
            counter = app.screen.query_one("#model-picker-status", Static)
            assert str(counter.content) == "1/2 · models"
            highlighted_styles = picker.get_component_styles("option-list--option-highlighted")
            assert highlighted_styles.background.a == 0
            highlighted = picker.get_option_at_index(picker.highlighted)
            assert highlighted.id == first.id  # the current model is preselected

            # Up/down navigates frequent models while the filter keeps focus.
            await pilot.press("down")
            await pilot.pause()
            assert search.has_focus  # focus stays in the search input
            assert picker.get_option_at_index(picker.highlighted).id == second.id
            assert str(counter.content) == "2/2 · models"
            assert str(picker.get_option_at_index(picker.highlighted).prompt).startswith("❯ ")
            await pilot.press("up")
            await pilot.pause()
            assert search.has_focus
            assert picker.get_option_at_index(picker.highlighted).id == first.id

            # continuing to type filters immediately while focus is still in search
            await type_text(pilot, "zhipu")
            await pilot.pause()
            status = str(app.screen.query_one("#model-picker-status", Static).content)
            assert "1" in status
            assert picker.get_option_at_index(picker.highlighted).id == second.id

            await pilot.press("left")
            assert search.cursor_position == 4 and "[Search all]" in str(tabs.content)
            await pilot.press("asterisk")
            assert search.value == "zhipu" and "★" in str(picker.options[0].prompt)
            await pilot.press("ctrl+f", "right")
            assert search.cursor_position == 5 and "★" not in str(picker.options[0].prompt)
            await pilot.press("tab")
            assert picker.has_focus and "[Search all]" in str(tabs.content)
            await pilot.press("shift+tab")
            assert search.has_focus and search.value == "zhipu"

            # empty search result: enter must not select or dismiss
            search.value = "nothing-matches"
            await pilot.pause()
            status = str(app.screen.query_one("#model-picker-status", Static).content)
            assert status == "No matching models"
            assert picker.highlighted is None
            await pilot.press("enter")
            await pilot.pause()
            assert screen_query(app, "#model-picker-options")
            assert app.current_entry.id == first.id

    asyncio.run(scenario())


def test_model_picker_keyboard_nav_and_thinking_direct_select_keeps_history(
    tmp_path: Path,
) -> None:
    first, second = make_grouped_entries(tmp_path)
    shared = FakeTuiSession(first, [])
    sessions = {first.id: shared, second.id: shared}
    app = make_grouped_app(tmp_path, sessions, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            picker = await open_model_picker(pilot, app)
            search = app.screen.query_one("#picker-search", Input)
            assert search.has_focus
            # Backwards from Favorites wraps to the last provider.
            await pilot.press("left")
            await pilot.pause()
            assert search.has_focus
            assert picker.get_option_at_index(picker.highlighted).id == second.id
            # enter directly from search box opens thinking picker for zhipu/glm-4.7
            await pilot.press("enter")
            await wait_until(
                lambda: bool(screen_query(app, "#thinking-picker-options")), pilot
            )
            thinking = app.screen.query_one("#thinking-picker-options", OptionList)
            await wait_until(lambda: thinking.has_focus, pilot)
            # the page opens on the model's own default (low); down once, then enter
            assert [str(option.prompt).strip() for option in thinking.options] == [
                "❯ low", "high"
            ]
            assert thinking.highlighted == 0
            await pilot.press("down")
            await pilot.press("enter")
            await wait_until(lambda: app.current_entry.id == second.id, pilot)
            assert app.current_thinking.effort == "high"
            assert app.created_sessions == [shared]  # existing session history preserved

    asyncio.run(scenario())



def test_thinking_cancel_returns_to_picker_and_applies_nothing(tmp_path: Path) -> None:
    first, second = make_grouped_entries(tmp_path)
    app = make_grouped_app(
        tmp_path,
        {first.id: FakeTuiSession(first, []), second.id: FakeTuiSession(second, [])},
        first,
        second,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            picker = await open_model_picker(pilot, app)
            await pilot.press("right", "right")
            picker.highlighted = next(
                index
                for index, option in enumerate(picker.options)
                if option.id == second.id
            )
            await pick_highlighted(pilot, picker)
            await wait_until(
                lambda: bool(screen_query(app, "#thinking-picker-options")), pilot
            )
            thinking = app.screen.query_one("#thinking-picker-options", OptionList)
            assert thinking.highlighted == 0  # a new model opens on its own default
            await pilot.press("escape")  # cancel the thinking stage
            await wait_until(
                lambda: bool(screen_query(app, "#model-picker-options")), pilot
            )
            assert app.current_entry.id == first.id  # nothing applied
            await pilot.press("escape")  # cancel the whole flow
            await wait_until(lambda: not screen_query(app, "#model-picker-options"), pilot)
            assert app.current_entry.id == first.id
            assert app.current_thinking is None
            assert app.query_one("#input", TextArea).has_focus

    asyncio.run(scenario())



def test_model_picker_confirms_thinking_and_switch(tmp_path: Path) -> None:
    first, second = make_grouped_entries(tmp_path)
    shared = FakeTuiSession(first, [])
    sessions = {first.id: shared, second.id: shared}
    app = make_grouped_app(tmp_path, sessions, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            startup = transcript_lines(app)
            picker = await open_model_picker(pilot, app)
            await pilot.press("right", "right")
            picker.highlighted = next(
                index
                for index, option in enumerate(picker.options)
                if option.id == second.id
            )
            await pick_highlighted(pilot, picker)
            await wait_until(
                lambda: bool(screen_query(app, "#thinking-picker-options")), pilot
            )
            thinking = app.screen.query_one("#thinking-picker-options", OptionList)
            prompts = [str(option.prompt).strip() for option in thinking.options]
            assert prompts == ["❯ low", "high"]  # only real intensities, no "provider default"
            assert app.screen.query_one("#thinking-picker").region.size == app.size
            assert str(app.screen.query_one(".card-count", Static).content).startswith("1/")
            thinking.highlighted = [prompt.strip() for prompt in prompts].index("high")
            await focus_and_enter(pilot, thinking)
            await wait_until(lambda: app.current_entry.id == second.id, pilot)
            assert app.current_thinking.effort == "high"
            status_model = str(app.query_one("#status-model", Static).content)
            assert "glm-4.7 · high" in status_model  # model and intensity, no provider
            assert "zhipu" not in status_model and "thinking:" not in status_model
            assert app.created_sessions == [shared]  # protocol-neutral history kept
            assert banner_count(app) == 1
            startup[3] = startup[3].replace("gpt-6-luna", "glm-4.7 · high")
            assert transcript_lines(app) == [
                *startup, "Switched to zhipu/glm-4.7 (thinking: high)."
            ]
            assert app.query_one("#input", TextArea).has_focus
            saved = yaml.safe_load((tmp_path / "models.yaml").read_text(encoding="utf-8"))
            assert saved["default_model"] == "zhipu/glm-4.7"
            assert saved["default_thinking"] == {"kind": "effort", "effort": "high"}

    asyncio.run(scenario())



def test_custom_model_manual_effort_can_be_set_and_cleared(tmp_path: Path) -> None:
    first, second = make_grouped_entries(tmp_path)
    manual = replace(first, reasoning_options=({"type": "manual_effort"},))
    shared = FakeTuiSession(second, [])
    app = make_grouped_app(tmp_path, {first.id: shared, second.id: shared}, second, manual)
    app._chat.switch_model(second, _effort_choices(second)[-1])

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            for expected, target in [(0, 3), (3, 0)]:
                app.query_one("#input", TextArea).text = f"/model {manual.id}"
                await pilot.press("enter")
                await wait_until(lambda: bool(screen_query(app, "#thinking-picker-options")), pilot)
                picker = app.screen.query_one("#thinking-picker-options", OptionList)
                assert picker.highlighted == expected
                assert "Use endpoint settings" in str(picker.options[0].prompt)
                picker.highlighted = target
                await focus_and_enter(pilot, picker)
                await pilot.pause()
                assert app.current_entry.id == manual.id
                assert (app.current_thinking.value if app.current_thinking else None) == (
                    "high" if target else None
                )

    asyncio.run(scenario())


def test_same_model_preselects_current_thinking(tmp_path: Path) -> None:
    first, second = make_grouped_entries(tmp_path)
    shared = FakeTuiSession(second, [])
    sessions = {first.id: shared, second.id: shared}
    app = make_grouped_app(tmp_path, sessions, second, first)
    selected = _effort_choices(second)[-1]  # high
    app._chat.switch_model(second, selected)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            # /model ID on the same model: preselect the current intensity
            app.query_one("#input", TextArea).text = "/model zhipu/glm-4.7"
            await pilot.press("enter")
            await wait_until(
                lambda: bool(screen_query(app, "#thinking-picker-options")), pilot
            )
            thinking = app.screen.query_one("#thinking-picker-options", OptionList)
            assert thinking.highlighted == 1  # index 1 = high, the intensity in use
            await pilot.press("escape")
            await pilot.pause()
            assert app.current_entry.id == second.id
            assert app.current_thinking is selected  # unchanged

    asyncio.run(scenario())



def _effort_choices(entry: ModelEntry) -> tuple[Any, ...]:
    from snow_agent.core.agent_models import thinking_choices

    return tuple(thinking_choices(entry))



def test_flat_model_switches_without_thinking_page(tmp_path: Path) -> None:
    first, second = make_grouped_entries(tmp_path)
    sessions = {first.id: FakeTuiSession(first, []), second.id: FakeTuiSession(second, [])}
    app = make_grouped_app(tmp_path, sessions, second, first)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            picker = await open_model_picker(pilot, app)
            await pilot.press("right", "right")
            picker.highlighted = next(
                index
                for index, option in enumerate(picker.options)
                if option.id == first.id
            )
            await pick_highlighted(pilot, picker)
            await wait_until(lambda: app.current_entry.id == first.id, pilot)
            assert app.current_thinking is None
            assert not screen_query(app, "#thinking-picker-options")

    asyncio.run(scenario())



def test_model_id_unknown_reports_error(tmp_path: Path) -> None:
    first, second = make_grouped_entries(tmp_path)
    app = make_grouped_app(
        tmp_path, {first.id: FakeTuiSession(first, [])}, first, second
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.query_one("#input", TextArea).text = "/model does-not-exist"
            await pilot.press("enter")
            await wait_until(
                lambda: any(
                    "does-not-exist" in line for line in transcript_lines(app)
                ),
                pilot,
            )
            assert app.current_entry.id == first.id

    asyncio.run(scenario())


def test_modals_fit_narrow_terminal_without_clipping(tmp_path: Path) -> None:
    first, second = make_grouped_entries(tmp_path)
    app = make_grouped_app(
        tmp_path,
        {first.id: FakeTuiSession(first, []), second.id: FakeTuiSession(second, [])},
        first,
        second,
    )

    async def scenario() -> None:
        async with app.run_test(size=(56, 18)) as pilot:
            await pilot.pause()
            picker = await open_model_picker(pilot, app)
            assert app.screen.query_one("#model-picker").region.size == app.size
            assert picker.region.height > app.size.height // 2
            await pilot.press("escape")
            await pilot.pause()
            await pilot.press("question_mark")
            await pilot.pause()
            assert_inline_card(app)
            counter = app.screen.query_one("#help-position", Static)
            before = str(counter.content)
            assert before.startswith("1–")
            await pilot.press("pagedown")
            await wait_until(lambda: str(counter.content) != before, pilot)
            assert not str(counter.content).startswith("1–")

    asyncio.run(scenario())



def test_model_with_intensities_starts_on_its_default_level(tmp_path: Path) -> None:
    """``medium`` when the model offers it.

    The session is built on it before the picker ever opens, and the banner
    and the status row name the model with it - without the provider.
    """
    first, second = make_grouped_entries(tmp_path)
    second = replace(
        second, reasoning_options=({"type": "effort", "values": ["low", "medium", "high"]},)
    )
    sessions = {first.id: FakeTuiSession(first, []), second.id: FakeTuiSession(second, [])}
    built: list[Any] = []

    def factory(entry: ModelEntry, tools: Any, thinking: Any = None) -> Any:
        built.append(thinking)
        return sessions[entry.id]

    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    app = tui.AgentTuiApp(
        entries=(second, first),
        entry=second,
        tools=WorkspaceTools(workspace),
        workspace=workspace,
        session_factory=factory,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            assert built and built[0].effort == "medium"  # the first session runs on it
            assert app.current_thinking.effort == "medium"
            assert transcript_lines(app)[3].endswith("glm-4.7 · medium")
            status_model = str(app.query_one("#status-model", Static).content)
            assert status_model.startswith("glm-4.7 · medium")
            assert "zhipu" not in status_model.lower()

    asyncio.run(scenario())


def test_direct_switch_applies_the_targets_default_level(tmp_path: Path) -> None:
    """/model ID for another model opens on that model's default; enter applies it.

    The entry offers no ``medium``, so its first level is the default.
    """
    first, second = make_grouped_entries(tmp_path)
    sessions = {first.id: FakeTuiSession(first, []), second.id: FakeTuiSession(second, [])}
    app = make_grouped_app(tmp_path, sessions, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.query_one("#input", TextArea).text = "/model zhipu/glm-4.7"
            await pilot.press("enter")
            await wait_until(
                lambda: bool(screen_query(app, "#thinking-picker-options")), pilot
            )
            thinking = app.screen.query_one("#thinking-picker-options", OptionList)
            assert thinking.highlighted == 0  # low
            await focus_and_enter(pilot, thinking)
            await wait_until(lambda: app.current_entry.id == second.id, pilot)
            assert app.current_thinking.effort == "low"
            assert sessions[first.id].thinking.effort == "low"  # the live session got it

    asyncio.run(scenario())


def test_switch_offers_the_intensity_in_use_when_the_model_has_it(tmp_path: Path) -> None:
    """A model that offers the level already in use opens on that level."""
    first, second = make_grouped_entries(tmp_path)
    levels = {"type": "effort", "values": ["low", "medium", "high"]}
    second = replace(second, reasoning_options=(levels,))
    other = replace(second, id="zai/glm-4.7", provider="zai", provider_name=None)
    shared = FakeTuiSession(second, [])
    sessions = {first.id: shared, second.id: shared, other.id: shared}
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    app = tui.AgentTuiApp(
        entries=(first, second, other),
        entry=second,
        tools=WorkspaceTools(workspace),
        workspace=workspace,
        session_factory=lambda entry, tools, thinking=None: sessions[entry.id],
    )
    high = ThinkingChoice(label="thinking: high", kind="effort", effort="high")
    app._chat.switch_model(second, high)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.query_one("#input", TextArea).text = "/model zai/glm-4.7"
            await pilot.press("enter")
            await wait_until(
                lambda: bool(screen_query(app, "#thinking-picker-options")), pilot
            )
            thinking = app.screen.query_one("#thinking-picker-options", OptionList)
            assert thinking.highlighted == 2  # high, the intensity in use
            await pilot.press("escape")
            await pilot.pause()
            assert app.current_entry.id == second.id and app.current_thinking == high

    asyncio.run(scenario())


def test_model_picker_hides_provider_prefix_and_keeps_distinct_model_suffix(
    tmp_path: Path,
) -> None:
    key = tmp_path / "k.env"
    key.write_text("fake-tui-key\n", encoding="utf-8")
    minimax = ModelEntry(
        id="minimax-cn-coding-plan/MiniMax-M3.1-Flash",
        provider="minimax-cn-coding-plan",
        protocol="anthropic",
        base_url="https://api.minimaxi.com/anthropic",
        model="MiniMax-M3.1-Flash",
        api_key_path=key,
        provider_name="MiniMax Token Plan (minimax.cn)",
    )
    aliased = ModelEntry(
        id="openrouter/anthropic/claude-3.7",
        provider="openrouter",
        protocol="openai",
        base_url="https://openrouter.ai/api/v1",
        model="anthropic/claude-3.7",
        api_key_path=key,
        provider_name="OpenRouter",
    )
    sessions = {
        minimax.id: FakeTuiSession(minimax, []),
        aliased.id: FakeTuiSession(aliased, []),
    }
    app = make_grouped_app(tmp_path, sessions, minimax, aliased)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            picker = await open_model_picker(pilot, app)
            prompts = [str(option.prompt) for option in picker.options if not option.disabled]
            assert prompts[0].startswith("❯ MiniMax-M3.1-Flash")
            assert "minimax-cn-coding-plan/" not in prompts[0]
            assert "MiniMax-M3.1-Flash ·" not in prompts[0]
            await pilot.press("left")
            alias = str(picker.options[0].prompt)
            assert alias.startswith("❯ claude-3.7 · anthropic/claude-3.7")
            assert "openrouter/" not in alias
            await pilot.press("asterisk")
            await pilot.resize_terminal(36, 16)
            await pilot.pause()
            assert "… ★" in str(picker.options[0].prompt)
            await pilot.press("right")

            # Filtering still matches by provider id and full entry id.
            search = app.screen.query_one("#picker-search", Input)
            await type_text(pilot, "minimax-cn-coding-plan")
            await pilot.pause()
            assert picker.get_option_at_index(picker.highlighted).id == minimax.id
            search.value = "openrouter/anthropic"
            await pilot.pause()
            assert picker.get_option_at_index(picker.highlighted).id == aliased.id

    asyncio.run(scenario())


def test_thinking_only_change_appends_note_and_preserves_prior_turns(
    tmp_path: Path,
) -> None:
    first, second = make_grouped_entries(tmp_path)
    shared = FakeTuiSession(second, [[TurnFinished("prior answer", ())]])
    sessions = {first.id: shared, second.id: shared}
    app = make_grouped_app(tmp_path, sessions, second, first)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            assert transcript_lines(app)[3].endswith("glm-4.7 · low")
            box = app.query_one("#input", TextArea)
            box.focus()
            await type_text(pilot, "hello")
            await pilot.press("enter")
            await wait_until(lambda: not app.turn_running, pilot)
            prior = transcript_lines(app)
            assert any("prior answer" in line for line in prior)

            box.text = "/model zhipu/glm-4.7"
            await pilot.press("enter")
            await wait_until(
                lambda: bool(screen_query(app, "#thinking-picker-options")), pilot
            )
            thinking = app.screen.query_one("#thinking-picker-options", OptionList)
            thinking.highlighted = 1  # high
            await focus_and_enter(pilot, thinking)
            await wait_until(
                lambda: app.current_thinking and app.current_thinking.effort == "high", pilot
            )

            assert banner_count(app) == 1
            prior[3] = prior[3].replace("glm-4.7 · low", "glm-4.7 · high")
            assert transcript_lines(app) == [
                *prior, "Switched to zhipu/glm-4.7 (thinking: high)."
            ]
            status_model = str(app.query_one("#status-model", Static).content)
            assert status_model.startswith("glm-4.7 · high")

    asyncio.run(scenario())


def test_failed_or_noop_model_switch_keeps_existing_banner_and_model(
    tmp_path: Path,
) -> None:
    first, second = make_grouped_entries(tmp_path)

    class FailingSession(FakeTuiSession):
        def switch_model(self, entry: ModelEntry, *, thinking: Any = None) -> None:
            raise SnowError("switch_broken", "cannot switch right now")

    sessions = {first.id: FailingSession(first, [])}
    app = make_grouped_app(tmp_path, sessions, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            # No-op switch (same model & thinking) does not reprint banner or post note.
            app._model_flow.switch_entry(first, None)
            await pilot.pause()
            assert banner_count(app) == 1
            assert "Switched to" not in transcript(app)

            # Failed switch keeps old banner & status model and prints error.
            app._model_flow.switch_entry(second, _effort_choices(second)[0])
            await pilot.pause()
            assert banner_count(app) == 1
            assert app.current_entry.id == first.id
            assert transcript_lines(app)[3].endswith("gpt-6-luna")
            assert str(app.query_one("#status-model", Static).content).startswith("gpt-6-luna")
            assert any(
                "Switch to zhipu/glm-4.7 failed (switch_broken); keeping gpt-6-luna." in line
                for line in transcript_lines(app)
            )

    asyncio.run(scenario())


def test_live_page_banner_updates_in_place_and_never_duplicates_after_scroll_off(
    tmp_path: Path,
) -> None:
    first, second = make_grouped_entries(tmp_path)
    shared = FakeTuiSession(first, [])
    app = make_grouped_app(tmp_path, {first.id: shared, second.id: shared}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app._turn_tail.clear_history()
            app._transcript_chunks.clear()
            app._writer.visual_thinking = True
            app._print_banner()
            await pilot.pause()

            assert app._turn_tail._banner in app._turn_tail._blocks
            assert app.transcript_text == ""
            page_text = "\n".join(app._turn_tail._banner.lines(app._turn_tail._width()))
            assert "gpt-6-luna" in page_text

            # While still on the live page, switching model repaints the banner in place.
            assert app._model_flow.switch_entry(second, _effort_choices(second)[-1]) is True
            await pilot.pause()
            assert app._turn_tail._banner in app._turn_tail._blocks
            page_text = "\n".join(app._turn_tail._banner.lines(app._turn_tail._width()))
            assert "glm-4.7 · high" in page_text
            assert "gpt-6-luna" not in page_text
            assert app.transcript_text == ""

            # Once the banner leaves the live page, another switch does not reprint a second one.
            app._turn_tail.flush()
            assert banner_count(app) == 1
            assert app._turn_tail._banner not in app._turn_tail._blocks
            chunks_before = len(app._transcript_chunks)

            assert app._model_flow.switch_entry(first, None) is True
            await pilot.pause()
            assert banner_count(app) == 1
            assert len(app._transcript_chunks) == chunks_before
            assert app._turn_tail._banner not in app._turn_tail._blocks
            # History still carries the updated banner for any later ctrl+o redraw.
            redrawn = app._turn_tail._banner.commit(app._turn_tail._width())
            assert "gpt-6-luna" in redrawn and "glm-4.7" not in redrawn

    asyncio.run(scenario())


def test_frequent_pins_persist_and_unpin_restores_usage_order(tmp_path: Path) -> None:
    first, second = make_grouped_entries(tmp_path)
    _use_models(first.id, second.id, first.id)
    app = make_grouped_app(tmp_path, {first.id: FakeTuiSession(first, [])}, first, second)
    before = (tmp_path / "models.yaml").read_bytes()

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            picker = await open_model_picker(pilot, app)
            hint = app.screen.query_one("#model-hint", Static)
            await pilot.press("down")
            assert "ctrl+f / * star" in str(hint.content)
            assert all("★" not in str(row.prompt) for row in picker.options)
            # A frequent model can be starred in place and stays highlighted.
            await pilot.press("asterisk")
            assert [row.id for row in picker.options] == [second.id, first.id]
            assert picker.highlighted == 0 and "★" in str(picker.options[0].prompt)
            await pilot.press("ctrl+f")
            assert picker.highlighted == 1 and "★" not in str(picker.options[1].prompt)
            await pilot.press("left")
            assert "ctrl+f / * star" in str(hint.content)
            await pilot.press("ctrl+f")
            assert "ctrl+f / * unstar" in str(hint.content)
            assert str(picker.options[0].prompt).startswith("❯ glm-4.7 ★")
            await pilot.press("asterisk")
            assert "ctrl+f / * star" in str(hint.content)
            assert "★" not in str(picker.options[0].prompt)
            await pilot.press("asterisk", "ctrl+c")
            picker = await open_model_picker(pilot, app)
            assert [row.id for row in picker.options] == [second.id, first.id]
            pinned, automatic = (str(row.prompt) for row in picker.options)
            assert pinned.startswith("  glm-4.7 ★")
            assert automatic.startswith("❯ gpt-6-luna")
            assert pinned.index("glm-4.7") == automatic.index("gpt-6-luna")
            await pilot.press("up")
            hint = app.screen.query_one("#model-hint", Static)
            assert "ctrl+f / * unstar" in str(hint.content)
            await pilot.press("ctrl+f")
            assert [row.id for row in picker.options] == [first.id, second.id]
            assert picker.highlighted == 1
            assert "ctrl+f / * star" in str(hint.content)
            assert "★" not in str(picker.options[1].prompt)
            assert app.current_entry.id == first.id
            assert (tmp_path / "models.yaml").read_bytes() == before

    asyncio.run(scenario())


def test_many_tabs_long_provider_list_and_pin_capacity(tmp_path: Path) -> None:
    base, _ = make_grouped_entries(tmp_path)
    entries = [
        replace(base, provider=f"p{i}", provider_name="Gateway", id=f"p{i}/same")
        for i in range(12)
    ]
    entries.extend(
        replace(base, provider="hub", id=f"hub/model-{i}", model=f"model-{i}")
        for i in range(120)
    )
    app = tui.AgentTuiApp(
        entries=tuple(entries), entry=entries[0], tools=WorkspaceTools(tmp_path),
        workspace=tmp_path, config_path=isolated_models_path(tmp_path, *entries),
        session_factory=lambda *args, **kwargs: FakeTuiSession(entries[0], []),
    )

    async def scenario() -> None:
        async with app.run_test(size=(44, 16)) as pilot:
            picker = await open_model_picker(pilot, app)
            tabs = app.screen.query_one("#model-tabs", Static)
            assert "[Favorites]" in str(tabs.content) and "…" in str(tabs.content)
            await pilot.press("right", "right")
            assert "[Gateway (p1)]" in str(tabs.content)
            assert [row.id for row in picker.options] == ["p1/same"]
            await pilot.press("left", "left", "left")
            assert "[hub]" in str(tabs.content)
            assert picker.option_count == 120
            await pilot.press("pagedown", "pagedown", "up", "up")
            assert picker.highlighted > 1
            position = picker.scroll_y, picker.highlighted
            await pilot.press("asterisk")
            assert (picker.scroll_y, picker.highlighted) == position
            await pilot.press("ctrl+f")
            search = app.screen.query_one("#picker-search", Input)
            search.value = "model-11"
            await pilot.pause()
            assert search.has_focus
            assert picker.option_count == 11
            await pilot.press("tab", "right")
            assert "[Search all]" in str(tabs.content)
            assert picker.option_count == 11
            await pilot.press("left")
            for _ in range(6):
                await pilot.press("asterisk", "down")
            await pilot.press("asterisk")
            hint = app.screen.query_one("#model-hint", Static)
            assert "Unstar one" in str(hint.content)
            assert "★" not in str(picker.options[6].prompt)
            pinned = [row.id for row in picker.options[:6]]
            search.value = ""
            await pilot.pause()
            await pilot.press("right")
            assert [row.id for row in picker.options] == pinned
            assert all("★" in str(row.prompt) for row in picker.options)
            await pilot.press("ctrl+f")
            assert [row.id for row in picker.options] == pinned[1:]

    asyncio.run(scenario())
