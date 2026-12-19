"""Headless Pilot tests for inline TUI terminal resize across states."""

from __future__ import annotations

import asyncio
from pathlib import Path

from textual.widgets import OptionList, Static, TextArea

from _agent_tui_harness import (
    FakeTuiSession,
    assert_inline_card,
    make_app,
    make_entries,
    open_model_picker,
    press_enter_and_finish,
    screen_query,
    transcript,
    type_text,
    wait_until,
)
from snow_agent.core.agent_loop import TextDelta, TurnFinished
from snow_agent.core.agent_tools import WorkspaceTools
from snow_agent.entrypoints import tui
from snow_agent.entrypoints.agent_tui.background_ui import BackgroundProcessScreen
from snow_agent.entrypoints.agent_tui.pickers import HelpScreen, ModelPickerScreen


def test_resize_shorter_trims_turn_tail_and_taller_preserves_state(tmp_path: Path) -> None:
    """Shrinking height trims TurnTail blocks to transcript once without duplicating;
    growing height preserves remaining page blocks and keeps submit working."""
    first, second = make_entries(tmp_path)
    turns = [
        [
            TextDelta(f"reply-{i} line-a\n\nreply-{i} line-b\n"),
            TurnFinished(f"reply-{i}", ()),
        ]
        for i in range(8)
    ]
    session = FakeTuiSession(first, turns)
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(90, 30)) as pilot:
            await pilot.pause()
            app._writer.visual_thinking = True
            for i in range(5):
                app.query_one("#input", TextArea).text = f"turn-{i}"
                await press_enter_and_finish(app, pilot)

            before_tail = len(app._turn_tail._blocks)
            assert before_tail >= 2

            # Shrink height significantly: TurnTail trims to fit smaller budget.
            await pilot.resize_terminal(90, 12)
            await pilot.pause()
            after_shrink_tail = len(app._turn_tail._blocks)
            assert after_shrink_tail < before_tail
            assert app._turn_tail._lines <= app._turn_tail._budget()
            assert app.size.width == 90
            assert app.size.height == 12
            assert app._input.region.width > 0

            # Grow back taller: no duplicate blocks flushed, subsequent turn still works.
            await pilot.resize_terminal(90, 32)
            await pilot.pause()
            grown_transcript = transcript(app)
            for i in range(5):
                assert grown_transcript.count(f"❯ turn-{i}") <= 1

            app.query_one("#input", TextArea).text = "turn-after-resize"
            await press_enter_and_finish(app, pilot)
            await pilot.pause()
            tail_text = "\n".join(
                line for b in app._turn_tail._blocks for line in b.lines(app.size.width)
            )
            combined = transcript(app) + "\n" + tail_text
            assert "❯ turn-after-resize" in combined
            assert combined.count("❯ turn-after-resize") == 1

    asyncio.run(scenario())


def test_resize_wraps_draft_keeps_slash_menu_and_pending_queue(tmp_path: Path) -> None:
    """Narrowing wraps long drafts to ChatInput width, keeps slash candidates open,
    and preserves queued drafts across mid-turn resizes."""
    first, second = make_entries(tmp_path)
    release = asyncio.Event()
    session = FakeTuiSession(
        first,
        [
            [release, TurnFinished("slow-done", ())],
            [TurnFinished("queued-done", ())],
        ],
    )
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(100, 26)) as pilot:
            await pilot.pause()

            # 1) Long draft + slash menu active across narrow/wide resizes.
            await type_text(pilot, "/mo")
            await wait_until(lambda: app._command_menu.display is True, pilot)
            assert "/model" in str(app._command_menu.content)

            await pilot.resize_terminal(46, 18)
            await pilot.pause()
            assert app._command_menu.display is True
            assert app._input.region.width <= 46
            assert app.cursor_position.y == app._input.region.y

            await pilot.resize_terminal(96, 24)
            await pilot.pause()
            assert app._command_menu.display is True
            assert app._input.region.width >= 80

            # Clear draft and test wrapping of a long multi-word draft.
            app._input.text = "alpha beta gamma delta epsilon zeta eta theta iota kappa"
            await pilot.resize_terminal(36, 18)
            await pilot.pause()
            wrapped_height = app._input.region.height
            assert wrapped_height >= 2
            await pilot.resize_terminal(100, 24)
            await pilot.pause()
            assert app._input.region.height == 1

            # 2) Mid-turn resize with queued draft preserves queue and executes it next.
            app._input.text = "slow-turn"
            await pilot.press("enter")
            await wait_until(lambda: app.turn_running, pilot)
            app._input.text = "queued-after-resize"
            await pilot.press("ctrl+n")
            await pilot.resize_terminal(52, 16)
            await pilot.pause()
            assert app._queue_view.display is True
            release.set()
            await wait_until(
                lambda: "queued-done" in (
                    transcript(app)
                    + "\n"
                    + "\n".join(
                        line
                        for b in app._turn_tail._blocks
                        for line in b.lines(app.size.width)
                    )
                ),
                pilot,
                timeout=6.0,
            )
            assert session.turn_texts == ["slow-turn", "queued-after-resize"]

    asyncio.run(scenario())


def test_resize_updates_modal_cards_and_cursor_positions(
    tmp_path: Path, snow_config: Path
) -> None:
    """Modal inline cards (/model, HelpScreen, /bg) re-measure card bounds and keep
    app.cursor_position valid on narrow and wide resizes."""
    first, second = make_entries(tmp_path)
    sessions = {
        first.id: FakeTuiSession(first, [[TurnFinished("ok", ())]]),
        second.id: FakeTuiSession(second, [[TurnFinished("ok", ())]]),
    }
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    tools = WorkspaceTools(workspace)
    app = tui.AgentTuiApp(
        entries=(first, second),
        entry=first,
        tools=tools,
        workspace=workspace,
        session_factory=lambda entry, _tools, thinking=None: sessions[entry.id],
    )

    async def scenario() -> None:
        async with app.run_test(size=(100, 28)) as pilot:
            await pilot.pause()

            # 1) /model full-viewport picker
            await open_model_picker(pilot, app)
            assert isinstance(app.screen, ModelPickerScreen)
            assert app.screen.query_one("#model-picker").region.size == app.size
            search = app.screen.query_one("#picker-search")

            await pilot.resize_terminal(48, 16)
            await pilot.pause()
            assert app.screen.query_one("#model-picker").region.size == app.size
            assert app.cursor_position.x >= search.region.x
            assert app.cursor_position.y == search.region.y

            await pilot.resize_terminal(105, 28)
            await pilot.pause()
            assert app.screen.query_one("#model-picker").region.size == app.size
            await pilot.press("escape")
            await wait_until(lambda: not isinstance(app.screen, ModelPickerScreen), pilot)

            # 2) HelpScreen modal card
            app.open_key_help()
            await wait_until(
                lambda: isinstance(app.screen, HelpScreen)
                and bool(screen_query(app, "#help-screen")),
                pilot,
            )
            assert_inline_card(app)
            await pilot.resize_terminal(50, 18)
            await pilot.pause()
            assert_inline_card(app)
            await pilot.press("escape")
            await wait_until(lambda: not isinstance(app.screen, HelpScreen), pilot)

            # 3) /bg interactive BackgroundProcessScreen while a bg task runs
            bg_res = await asyncio.to_thread(
                tools.execute,
                "Bash",
                {"command": "echo bg-resize-line; sleep 1.8", "timeout": 1},
            )
            assert bg_res.get("ok") is True
            app._refresh_bg_view()
            await type_text(pilot, "/bg")
            await pilot.press("enter")
            await wait_until(
                lambda: isinstance(app.screen, BackgroundProcessScreen)
                and bool(screen_query(app, "#bg-preview")),
                pilot,
            )
            assert_inline_card(app)

            await pilot.resize_terminal(44, 16)
            await pilot.pause()
            assert_inline_card(app)
            preview = str(app.screen.query_one("#bg-preview", Static).content)
            assert "bg-1" in preview
            assert app.screen.query_one(OptionList).region.width < 44
            # Cursor stays positioned inside the active card list rather than
            # drifting into stale coordinates after resize.
            opt_list = app.screen.query_one(OptionList)
            assert app.cursor_position.y >= opt_list.region.y
            assert app.cursor_position.y < opt_list.region.bottom

            await pilot.resize_terminal(96, 26)
            await pilot.pause()
            assert_inline_card(app)
            await pilot.press("escape")
            await wait_until(lambda: not isinstance(app.screen, BackgroundProcessScreen), pilot)

    try:
        asyncio.run(scenario())
    finally:
        tools.close()
