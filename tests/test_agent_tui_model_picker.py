"""Model and thinking modals with a fake AgentSession."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

from textual.widgets import Input, OptionList, Static, TextArea

from _agent_tui_harness import (
    FakeTuiSession,
    focus_and_enter,
    make_grouped_app,
    make_grouped_entries,
    open_model_picker,
    pick_highlighted,
    screen_query,
    transcript_lines,
    type_text,
    wait_until,
)
from snow_agent.core.agent_models import ModelEntry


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
            assert "── Zhipu GLM ──" in prompts
            assert "── openai ──" in prompts
            assert any("● gpt-6-luna" in prompt for prompt in prompts)
            highlighted = picker.get_option_at_index(picker.highlighted)
            assert highlighted.id == first.id  # the current model is preselected

            # up/down from search box moves highlight across groups, skipping disabled headers
            await pilot.press("down")
            await pilot.pause()
            assert search.has_focus  # focus stays in the search input
            assert picker.get_option_at_index(picker.highlighted).id == second.id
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

            # empty search result: enter must not select or dismiss
            search.value = "nothing-matches"
            await pilot.pause()
            status = str(app.screen.query_one("#model-picker-status", Static).content)
            assert "no model matches" in status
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
            # down skips the disabled "── Zhipu GLM ──" header onto zhipu/glm-4.7
            await pilot.press("down")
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
            # keyboard down twice (default -> low -> high) then enter
            await pilot.press("down")
            await pilot.press("down")
            await pilot.press("enter")
            await wait_until(lambda: app.current_entry.id == second.id, pilot)
            assert app.current_thinking.effort == "high"
            assert app.session is shared  # existing session history preserved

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
            assert thinking.highlighted == 0  # provider default for a new model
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
            picker = await open_model_picker(pilot, app)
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
            prompts = [str(option.prompt) for option in thinking.options]
            assert prompts[0] == "provider default"
            assert "thinking: high" in prompts
            thinking.highlighted = prompts.index("thinking: high")
            await focus_and_enter(pilot, thinking)
            await wait_until(lambda: app.current_entry.id == second.id, pilot)
            assert app.current_thinking.effort == "high"
            status_model = str(app.query_one("#status-model", Static).content)
            assert "zhipu/glm-4.7" in status_model and "thinking: high" in status_model
            assert app.session is shared  # protocol-neutral history kept
            assert any(
                "Switched to zhipu/glm-4.7 (thinking: high)." in line
                for line in transcript_lines(app)
            )
            assert app.query_one("#input", TextArea).has_focus

    asyncio.run(scenario())



def test_same_model_preselects_current_thinking(tmp_path: Path) -> None:
    first, second = make_grouped_entries(tmp_path)
    shared = FakeTuiSession(second, [])
    sessions = {first.id: shared, second.id: shared}
    app = make_grouped_app(tmp_path, sessions, second, first)
    selected = _effort_choices(second)[-1]  # thinking: high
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
            assert thinking.highlighted == 2  # index 2 = thinking: high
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
            dialog = app.screen.query_one("#model-picker")
            assert dialog.region.x >= 0 and dialog.region.right <= 56
            assert dialog.region.bottom <= 18
            assert picker.region.height >= 3
            await pilot.press("escape")
            await pilot.pause()
            await pilot.press("question_mark")
            await pilot.pause()
            help_dialog = app.screen.query_one("#help-screen")
            assert help_dialog.region.x >= 0 and help_dialog.region.right <= 56
            assert help_dialog.region.bottom <= 18

    asyncio.run(scenario())



def test_model_picker_row_annotates_retire_date(tmp_path: Path) -> None:
    """A model's provider-published retire date shows in its row label."""
    first, second = make_grouped_entries(tmp_path)
    retiring = replace(first, retire_date="2026-12-11")
    app = make_grouped_app(
        tmp_path,
        {retiring.id: FakeTuiSession(retiring, []), second.id: FakeTuiSession(second, [])},
        retiring,
        second,
    )

    async def scenario() -> None:
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            picker = await open_model_picker(pilot, app)
            prompts = [str(option.prompt) for option in picker.options]
            retiring_prompt = next(prompt for prompt in prompts if "gpt-6-luna" in prompt)
            assert "· retires 2026-12-11" in retiring_prompt
            plain_prompt = next(prompt for prompt in prompts if "zhipu/glm-4.7" in prompt)
            assert "retires" not in plain_prompt

    asyncio.run(scenario())

