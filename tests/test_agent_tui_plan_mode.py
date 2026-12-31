"""Plan mode in the chat TUI: the shift+tab switch and its badge, the question
and plan cards, and the chat hosting the two Plan-only tools of a real agent
session (the turn parks on the card and continues with the answer).

Card tests push the card on the harness app; integration tests build the app
on a real ``AgentTools`` and real ``AgentSession`` driven by a scripted model.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from textual.containers import VerticalScroll
from textual.widgets import Input, OptionList, Static, TextArea

from _agent_tui_harness import (
    FakeTuiSession,
    assert_inline_card,
    isolated_models_path,
    make_app,
    make_entries,
    transcript_lines,
    type_text,
    wait_until,
)
from snow_agent.core.agent_capability_tools import AgentTools
from snow_agent.core.agent_loop import AgentSession
from snow_agent.core.agent_models import ModelEntry
from snow_agent.core.agent_plan import AUTO, PLAN, PLAN_TOOL, QUESTION_TOOL
from snow_agent.core.model_messages import ToolCall
from snow_agent.entrypoints import tui
from snow_agent.entrypoints.agent_tui.plan_mode import PlanScreen, QuestionScreen
from snow_agent.entrypoints.agent_tui.status import status_metadata
from test_agent_plan import ARGS, PLAN_ARGS, install_adapter, names, results

QUESTION_ONE = "Which storage engine should the cache use?"
QUESTION_TWO = "How are migrations run?"


def make_plan_app(tmp_path: Path) -> Any:
    """The real app on a real tool set (channel included) and real sessions.

    The session the factory builds is recorded on ``app.created_sessions``.
    """
    first, second = make_entries(tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()

    def factory(entry: Any, tools: Any, thinking: Any = None) -> Any:
        session = AgentSession(entry, tools, primer=tools.primer())
        created.append(session)
        return session

    created: list[Any] = []
    app = tui.AgentTuiApp(
        entries=(first, second),
        entry=first,
        tools=AgentTools(workspace, config_dir=tmp_path / "config"),
        workspace=workspace,
        session_factory=factory,
        config_path=isolated_models_path(tmp_path, first, second),
    )
    app.created_sessions = created
    return app


async def send(app: Any, pilot: Any, text: str) -> None:
    app.query_one("#input", TextArea).text = text
    await pilot.press("enter")


async def enter_plan_mode(app: Any, pilot: Any) -> None:
    await pilot.press("shift+tab")
    await wait_until(lambda: app._chat.mode == PLAN, pilot)


async def wait_for_card(app: Any, pilot: Any) -> None:
    await wait_until(lambda: app._plan.card_open(), pilot)
    await pilot.pause()
    assert_inline_card(app)


def badge(app: Any) -> str:
    return str(app.query_one("#status-model", Static).content)


def card_text(app: Any) -> str:
    return "\n".join(str(widget.content) for widget in app.screen.query(Static))


def push_question(app: Any, answers: list[Any]) -> None:
    """Open the question card for the two sample questions on the harness app."""
    app.push_screen(QuestionScreen(ARGS["questions"], app.cancel_exit_window), answers.append)


def rows(option_list: OptionList) -> list[str]:
    # without the two-cell highlight marker ("❯ " or "  ")
    return [
        str(option_list.get_option_at_index(index).prompt)[2:]
        for index in range(option_list.option_count)
    ]


def question_script(entry: ModelEntry, history: Any, schemas: list[dict]) -> Any:
    """Ask, then use the answer."""
    if not results(history):
        assert names(schemas)[-3:-1] == [QUESTION_TOOL, PLAN_TOOL]
        return [ToolCall("q1", QUESTION_TOOL, ARGS)]
    assert results(history)["q1"]["data"]["cancelled"] is False
    return "SQLite with Alembic and manual migrations"


def plan_script(entry: ModelEntry, history: Any, schemas: list[dict]) -> Any:
    """Submit the plan; once approved for implementation, write one file."""
    paired = results(history)
    if not paired:
        return [ToolCall("p1", PLAN_TOOL, PLAN_ARGS)]
    assert paired["p1"]["data"]["decision"] == "execute"
    if "w1" not in paired:
        return [ToolCall("w1", "Write", {"file_path": "out.txt", "content": "done\n"})]
    return "implemented"


# ---- shift+tab and the badge ----------------------------------------------------


def test_shift_tab_switches_modes_and_the_badge_and_help_follow(tmp_path: Path) -> None:
    app = make_plan_app(tmp_path)

    async def scenario() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            assert badge(app) == "gpt-6-luna · auto"
            assert ("Mode", "Auto") in app._session_info()
            await enter_plan_mode(app, pilot)
            assert app._chat.mode == PLAN
            assert badge(app) == "gpt-6-luna · plan"
            assert ("Mode", "Plan") in app._session_info()
            assert "Plan mode · read-only research and questions" in "\n".join(
                transcript_lines(app)
            )
            # the read-only set, and now the two Plan tools with the chat as host
            offered = names(app.created_sessions[0]._schemas())
            assert "Write" not in offered and "Bash" not in offered
            assert offered[-3:] == [QUESTION_TOOL, PLAN_TOOL, "Subagent"]
            await pilot.press("shift+tab")
            await wait_until(lambda: app._chat.mode == AUTO, pilot)
            assert badge(app) == "gpt-6-luna · auto"
            assert names(app.created_sessions[0]._schemas())[-1] == "Subagent"
            await pilot.press("question_mark")
            await pilot.pause()
            help_text = card_text(app)
            assert "shift+tab" in help_text and "Plan mode" in help_text

    asyncio.run(scenario())


def test_shift_tab_during_a_turn_keeps_the_mode_and_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = asyncio.Event()

    async def script(entry: ModelEntry, history: Any, schemas: list[dict]) -> str:
        await gate.wait()
        return "done"

    install_adapter(monkeypatch, script)
    app = make_plan_app(tmp_path)

    async def scenario() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            await send(app, pilot, "look around")
            await wait_until(lambda: app.turn_running, pilot)
            await pilot.press("shift+tab")
            await pilot.pause()
            assert app._chat.mode == AUTO and badge(app) == "gpt-6-luna · auto"
            assert "Finish or stop the turn (ctrl+c) before switching modes." in (
                "\n".join(transcript_lines(app))
            )
            gate.set()
            await wait_until(lambda: not app.turn_running, pilot)
            await enter_plan_mode(app, pilot)  # the idle boundary is where it switches

    asyncio.run(scenario())


def test_a_new_session_returns_to_auto(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_adapter(monkeypatch, lambda entry, history, schemas: "ok")
    app = make_plan_app(tmp_path)

    async def scenario() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            await enter_plan_mode(app, pilot)
            await send(app, pilot, "/new")
            await pilot.pause()
            assert app._chat.mode == AUTO
            assert badge(app) == "gpt-6-luna · auto"

    asyncio.run(scenario())


def test_a_goal_is_refused_in_plan_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_adapter(monkeypatch, lambda entry, history, schemas: "ok")
    app = make_plan_app(tmp_path)

    async def scenario() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            await enter_plan_mode(app, pilot)
            await send(app, pilot, "/goal ship it")
            await pilot.pause()
            joined = "\n".join(transcript_lines(app))
            assert "Plan mode is read-only: starting a goal changes the workspace" in joined
            assert "Press shift+tab to switch to Auto mode first." in joined
            assert app._chat.goal_snapshot is None

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("width", "mode", "expected"),
    [
        (100, "auto", "gpt-6-luna · medium · auto · final-only · tool-detail"),
        (100, "plan", "gpt-6-luna · medium · plan · final-only · tool-detail"),
        (60, "auto", "gpt-6-luna · medium · final-only · tool-detail"),  # the name stays whole
        (14, "plan", "plan"),  # plan outlives the model label and every other badge
    ],
)
def test_the_status_badge_keeps_plan_and_drops_auto_first(
    width: int, mode: str, expected: str
) -> None:
    _, model = status_metadata(
        width,
        path="/home/u/ws",
        branch="main",
        model="gpt-6-luna",
        thinking="medium",
        views=("final-only", "tool-detail"),
        usage=None,
        mode=mode,
    )
    assert str(model) == expected


# ---- the question card ------------------------------------------------------------


def test_long_question_scrolls_without_losing_choices_or_input(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    app = make_app(tmp_path, {first.id: FakeTuiSession(first, [])}, first, second)
    question = {**ARGS["questions"][0], "question": QUESTION_ONE * 12}

    async def scenario() -> None:
        async with app.run_test(size=(48, 12)) as pilot:
            app.push_screen(QuestionScreen([question], app.cancel_exit_window))
            await pilot.pause()
            details = app.screen.query_one(VerticalScroll)
            options = app.screen.query_one(OptionList)
            await pilot.press("pagedown")
            assert details.scroll_y > 0 and options.highlighted == 0
            assert options.region.bottom < app.size.height
            await pilot.press("up", "enter")
            field = app.screen.query_one("#choice-field", Input)
            assert field.has_focus and field.region.bottom < app.size.height
            await pilot.press("escape")
            assert options.has_focus and options.region.bottom < app.size.height

    asyncio.run(scenario())


def test_question_card_walks_questions_and_takes_its_own_text(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    app = make_app(tmp_path, {first.id: FakeTuiSession(first, [])}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            answers: list[Any] = []
            push_question(app, answers)
            await pilot.pause()
            assert "Storage" in card_text(app) and QUESTION_ONE in card_text(app)
            assert "Zero-config, file-based." in card_text(app)  # the highlighted option
            options = app.screen.query_one("#choice-options", OptionList)
            assert rows(options) == ["SQLite", "Redis", "Other…"]
            assert "←/→ question" in card_text(app)

            await pilot.press("down")
            await pilot.pause()
            assert "Needs a server." in card_text(app)
            await pilot.press("enter")  # Redis: on to the second question
            await pilot.pause()
            assert "Question 2 of 2 · Migrations" in card_text(app)
            assert rows(options) == ["[ ] Alembic", "[ ] Manual", "Other…", "Submit · 0 selected"]
            await pilot.press("enter")  # mark Alembic
            await pilot.press("down")
            await pilot.press("enter")  # mark Manual
            await pilot.pause()
            assert rows(options) == ["[x] Alembic", "[x] Manual", "Other…", "Submit · 2 selected"]

            await pilot.press("left")  # back to the first question
            await pilot.pause()
            assert "Question 1 of 2 · Storage" in card_text(app)
            await pilot.press("down")
            await pilot.press("down")
            await pilot.press("enter")  # Other…: the user's own answer
            await pilot.pause()
            field = app.screen.query_one("#choice-field", Input)
            assert field.display is True and field.has_focus
            await pilot.press("enter")  # nothing typed: the field stays
            await pilot.pause()
            assert "Type an answer, or press esc to go back" in card_text(app)
            assert app.screen.query_one("#choice-field", Input).has_focus
            await type_text(pilot, "Postgres")
            await pilot.press("enter")
            await pilot.pause()
            assert "Question 2 of 2 · Migrations" in card_text(app)
            assert rows(options) == ["[x] Alembic", "[x] Manual", "Other…", "Submit · 2 selected"]
            await pilot.press("down")
            await pilot.press("down")
            await pilot.press("down")
            await pilot.press("enter")  # Submit · 2 selected
            await wait_until(lambda: bool(answers), pilot)
            assert answers == [
                {
                    "answers": [
                        {"header": "Storage", "question": QUESTION_ONE, "answer": ["Postgres"]},
                        {
                            "header": "Migrations",
                            "question": QUESTION_TWO,
                            "answer": ["Alembic", "Manual"],
                        },
                    ]
                }
            ]
            assert app.query_one("#input", TextArea).has_focus  # back in the draft

    asyncio.run(scenario())


def test_question_card_escape_dismisses_and_the_draft_keeps_focus(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    app = make_app(tmp_path, {first.id: FakeTuiSession(first, [])}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            answers: list[Any] = []
            push_question(app, answers)
            await pilot.pause()
            await pilot.press("down")
            await pilot.press("down")
            await pilot.press("enter")  # the text field
            await pilot.pause()
            await pilot.press("escape")  # leaves the field, the card stays
            await pilot.pause()
            assert app.screen.query_one("#choice-field", Input).display is False
            assert isinstance(app.screen, QuestionScreen)
            await pilot.press("escape")
            await wait_until(lambda: bool(answers), pilot)
            assert answers == [None]
            await pilot.pause()
            assert app.query_one("#input", TextArea).has_focus

    asyncio.run(scenario())


# ---- the chat hosting the two tools --------------------------------------------------


def test_a_question_parks_the_turn_and_the_summary_stays_in_the_transcript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests = install_adapter(monkeypatch, question_script)
    app = make_plan_app(tmp_path)

    async def scenario() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            await enter_plan_mode(app, pilot)
            await send(app, pilot, "plan it")
            await wait_for_card(app, pilot)
            assert isinstance(app.screen, QuestionScreen)
            assert app.turn_running  # parked, not finished
            # the card covers the live page, so the page went to the scrollback first
            assert "plan it" in "\n".join(transcript_lines(app))
            await pilot.press("enter")  # SQLite
            await pilot.press("enter")  # Alembic, on the second question
            await pilot.press("down")
            await pilot.press("down")
            await pilot.press("down")
            await pilot.press("enter")  # Submit · 1 selected
            await wait_until(lambda: not app.turn_running, pilot)
            await pilot.pause()
            assert len(requests) == 2  # one request before the answer, one after
            first_answer = results(requests[1][0])["q1"]["data"]
            assert first_answer["answers"][0]["answer"] == ["SQLite"]
            assert first_answer["answers"][1]["answer"] == ["Alembic"]
            lines = transcript_lines(app)
            joined = "\n".join(lines)
            assert f"Storage: {QUESTION_ONE}\n→ SQLite" in joined
            assert f"Migrations: {QUESTION_TWO}\n→ Alembic" in joined
            assert "SQLite with Alembic and manual migrations" in joined
            assert app._plan.card_open() is False and app._chat.mode == PLAN
            assert app.query_one("#input", TextArea).has_focus

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel_key", ["escape", "ctrl+c"])
def test_dismissing_the_question_tells_the_model_and_the_turn_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel_key: str
) -> None:
    def script(entry: ModelEntry, history: Any, schemas: list[dict]) -> Any:
        if not results(history):
            return [ToolCall("q1", QUESTION_TOOL, ARGS)]
        assert results(history)["q1"]["data"] == {"answers": [], "cancelled": True}
        return "went with SQLite by default"

    install_adapter(monkeypatch, script)
    app = make_plan_app(tmp_path)

    async def scenario() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            await enter_plan_mode(app, pilot)
            await send(app, pilot, "plan it")
            await wait_for_card(app, pilot)
            if cancel_key == "ctrl+c":
                await pilot.press("down", "down", "enter")
                await wait_until(
                    lambda: app.screen.query_one("#choice-field", Input).has_focus, pilot
                )
                await type_text(pilot, "discarded answer")
                await pilot.press(cancel_key)
                assert app.turn_running and not app._exit_window_open
                assert not app.screen.query_one("#choice-field", Input).display
            await pilot.press(cancel_key)
            await wait_until(lambda: not app.turn_running, pilot)
            await pilot.pause()
            joined = "\n".join(transcript_lines(app))
            assert "question dismissed" in joined
            assert "went with SQLite by default" in joined
            assert "discarded answer" not in joined
            assert "turn cancelled" not in joined.lower()
            assert not app._plan.card_open() and not app._exit_window_open
            assert app._chat.pending_interaction is None
            assert app._chat.runtime._state.binding.tools.interaction.pending is None

    asyncio.run(scenario())


def test_an_approved_plan_switches_to_auto_inside_the_turn_and_is_implemented(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_adapter(monkeypatch, plan_script)
    app = make_plan_app(tmp_path)

    async def scenario() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            await enter_plan_mode(app, pilot)
            await send(app, pilot, "plan the cache")
            await wait_for_card(app, pilot)
            assert isinstance(app.screen, PlanScreen)
            assert app._chat.mode == PLAN and badge(app).startswith("gpt-6-luna · plan")
            assert app.screen.query_one(".card-title", Static).content == "Implement this plan?"
            assert rows(app.screen.query_one("#choice-options", OptionList)) == [
                "Yes, implement this plan",
                "No, save plan only",
                "No, tell Snow what to change",
            ]
            # the plan itself is in the scrollback before its card
            joined = "\n".join(transcript_lines(app))
            assert "Plan submitted" in joined and "Add the store." in joined
            await pilot.press("enter")
            await wait_until(lambda: not app.turn_running, pilot)
            await pilot.pause()
            assert (app.workspace_path / "out.txt").read_text(encoding="utf-8") == "done\n"
            assert app._chat.mode == AUTO
            assert badge(app).startswith("gpt-6-luna · auto")
            joined = "\n".join(transcript_lines(app))
            assert "plan approved · implementing in Auto mode" in joined
            assert "implemented" in joined
            assert app._plan.card_open() is False

    asyncio.run(scenario())


def test_saving_the_plan_only_writes_the_plan_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def script(entry: ModelEntry, history: Any, schemas: list[dict]) -> Any:
        paired = results(history)
        if not paired:
            return [ToolCall("p1", PLAN_TOOL, PLAN_ARGS)]
        assert "Write" in names(schemas)
        path = paired["p1"]["data"]["path"]
        if "b1" not in paired:  # the note asks for the directory first
            return [ToolCall("b1", "Bash", {"command": "mkdir -p docs/plans"})]
        if "w1" not in paired:
            args = {"file_path": path, "content": PLAN_ARGS["plan"] + "\n"}
            return [ToolCall("w1", "Write", args)]
        return f"saved to {path}"

    install_adapter(monkeypatch, script)
    app = make_plan_app(tmp_path)

    async def scenario() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            await enter_plan_mode(app, pilot)
            await send(app, pilot, "plan the cache")
            await wait_for_card(app, pilot)
            await pilot.press("down")
            await pilot.press("enter")  # Open the plan path field.
            await pilot.pause()
            field = app.screen.query_one("#choice-field", Input)
            assert field.value == "docs/plans/cache.md" and field.has_focus
            await type_text(pilot, "2")
            await pilot.press("enter")
            await wait_until(lambda: not app.turn_running, pilot)
            await pilot.pause()
            saved = app.workspace_path / "docs" / "plans" / "cache.md2"
            assert saved.read_text(encoding="utf-8") == PLAN_ARGS["plan"] + "\n"
            assert not (app.workspace_path / "out.txt").exists()
            assert app._chat.mode == AUTO
            assert "plan approved · saving to docs/plans/cache.md2" in "\n".join(
                transcript_lines(app)
            )

    asyncio.run(scenario())


def test_staying_in_plan_returns_the_feedback_from_the_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fresh = True  # a new turn starts with a submission

    def script(entry: ModelEntry, history: Any, schemas: list[dict]) -> Any:
        nonlocal fresh
        paired = results(history)
        if fresh:
            fresh = False
            return [ToolCall("p1" if not paired else "p2", PLAN_TOOL, PLAN_ARGS)]
        call = "p1" if "p2" not in paired else "p2"
        data = paired[call]["data"]
        assert data["decision"] == "revise" and "Write" not in names(schemas)
        assert "wait for the user's input" in data["note"]
        fresh = True
        return "revised plan" if data.get("feedback") else "still here"

    requests = install_adapter(monkeypatch, script)
    app = make_plan_app(tmp_path)

    async def scenario() -> None:
        async with app.run_test(size=(100, 30)) as pilot:
            await enter_plan_mode(app, pilot)
            await send(app, pilot, "plan the cache")
            await wait_for_card(app, pilot)
            await pilot.press("down", "enter")  # open the suggested path field
            await wait_until(lambda: app.screen.query_one("#choice-field", Input).has_focus, pilot)
            await pilot.press("ctrl+c")  # return to choices
            assert app.turn_running and not app._exit_window_open
            assert not app.screen.query_one("#choice-field", Input).display
            await pilot.press("ctrl+c")  # keep planning, without a comment
            await wait_until(lambda: not app.turn_running, pilot)
            await pilot.pause()
            assert results(requests[1][0])["p1"]["data"]["decision"] == "revise"
            assert "feedback" not in results(requests[1][0])["p1"]["data"]
            await send(app, pilot, "again")
            await wait_for_card(app, pilot)
            await pilot.press("down")
            await pilot.press("down")
            await pilot.press("enter")  # Open the feedback field.
            await pilot.pause()
            assert app.screen.query_one("#choice-field", Input).has_focus
            await type_text(pilot, "Use Redis")
            await pilot.press("enter")
            await wait_until(lambda: not app.turn_running, pilot)
            await pilot.pause()
            assert app._chat.mode == PLAN and badge(app).startswith("gpt-6-luna · plan")
            assert results(requests[3][0])["p2"]["data"]["feedback"] == "Use Redis"
            joined = "\n".join(transcript_lines(app))
            assert "plan kept open" in joined
            assert not app._exit_window_open
            assert "plan kept open · feedback: Use Redis" in joined
            assert "still here" in joined and "revised plan" in joined

    asyncio.run(scenario())
