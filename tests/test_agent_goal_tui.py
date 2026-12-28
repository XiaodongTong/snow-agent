"""TUI integration tests for the ``/goal`` chat command family.

The real App runs with scripted worker sessions (the harness fakes) and a
scripted reviewer session factory, so no network is involved. Covered: the
full start -> review -> achieved loop, live steering with recall and its
priority over a premature pass, ctrl+c pause in the worker and the check
phase with /goal resume afterwards, the budget stop with explicit budget
extension, ctrl+o / ctrl+t filtering over goal rows, /goal status, /goal
clear, the session-switch note, the second-goal rejection and the /goal
parse errors. All assertions read the append-only transcript and the live
region widgets.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from textual.widgets import TextArea

from _agent_tui_harness import (
    FakeTuiSession,
    WaitCancel,
    make_app,
    make_entries,
    transcript,
    type_text,
    wait_until,
)
from _platform_checks import probe_pid, shell_command
from snow_agent.core.agent_goal import GoalBudget, GoalCriteria, GoalSnapshot
from snow_agent.core.agent_loop import TurnCancelled, TurnFinished
from snow_agent.core.agent_tools import FileChange
from snow_agent.entrypoints.agent_tui.goal_commands import goal_status_view
from snow_agent.entrypoints.agent_tui.status import SPINNER_FRAMES

ACHIEVED_REPLY = json.dumps(
    {"verdict": "achieved", "summary": "goal met", "gaps": [], "evidence": ["a.md"]}
)
CONTINUE_REPLY = json.dumps(
    {
        "verdict": "continue",
        "summary": "b is missing",
        "gaps": ["b.md is still missing"],
        "evidence": [],
    }
)


@pytest.fixture
def entries(tmp_path: Path):
    return make_entries(tmp_path)


def status_text(app: Any) -> str:
    return str(app.query_one("#status").content)


def queue_text(app: Any) -> str:
    widget = app.query_one("#queue-view")
    return str(widget.content) if widget.display else ""


async def submit_and_wait_idle(app: Any, pilot: Any, text: str) -> None:
    await type_text(pilot, text)
    await pilot.press("enter")
    await wait_until(lambda: not app.turn_running, pilot)


async def start_goal(app: Any, pilot: Any, command: str) -> None:
    await type_text(pilot, command)
    await pilot.press("enter")
    await wait_until(lambda: app._chat.goal_snapshot is not None, pilot)


async def wait_goal_status(app: Any, pilot: Any, status: str) -> None:
    await wait_until(
        lambda: app._chat.goal_snapshot is not None
        and app._chat.goal_snapshot.status == status,
        pilot,
    )


def _wait_pid_gone(pid: int, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            probe_pid(pid)
        except OSError:
            return
        time.sleep(0.05)
    raise AssertionError(f"pid {pid} survived the interrupt")


# ---- full loop ---------------------------------------------------------------------


def test_goal_reviewer_loop_reaches_achieved(tmp_path: Path,entries) -> None:
    async def scenario() -> None:
        first, second = entries
        worker = FakeTuiSession(
            first,
            [
                [TurnFinished(reply="made a.md", files=(FileChange("a.md", "created"),))],
                [TurnFinished(reply="made b.md too", files=(FileChange("b.md", "created"),))],
            ],
        )
        reviewer = FakeTuiSession(
            first,
            [
                [TurnFinished(reply=CONTINUE_REPLY, files=())],
                [TurnFinished(reply=ACHIEVED_REPLY, files=())],
            ],
        )
        app = make_app(
            tmp_path,
            {"gpt-6-luna": worker},
            first,
            second,
            reviewer_factory=lambda entry, tools: reviewer,
        )
        async with app.run_test() as pilot:
            await start_goal(app, pilot, "/goal create a.md and b.md")
            await wait_goal_status(app, pilot, "achieved")
            text = transcript(app)
            assert "goal started · max 8 rounds · 0 checks + reviewer" in text
            assert "goal round 1/8" in text
            assert "● review [continue] · b is missing" in text
            assert "gap: b.md is still missing" in text
            assert "goal round 2/8" in text
            assert "✓ review [achieved] · goal met" in text
            assert "goal achieved · 2/8 rounds" in text
            assert text.count("Total time: ") == 2
            first_total = text.index("Total time: ")
            assert text.index("review [continue]") < first_total < text.index("goal round 2/8")
            assert text.index("review [achieved]") < text.rindex("Total time: ")
            # The constructed round prompt is never echoed as a user block.
            assert "❯ [Goal Round 1/8]" not in text
            assert worker.turn_texts[0].startswith("[Goal Round 1/8]")
            assert worker.turn_texts[1].startswith("[Goal Round 2/8]")
            assert "b.md is still missing" in worker.turn_texts[1]
            assert status_text(app).startswith("goal achieved (2/8)")
            # The reviewer turns never joined the worker's turn list.
            assert len(worker.turn_texts) == 2

    asyncio.run(scenario())

def test_goal_steering_while_running_and_recall(tmp_path: Path,entries) -> None:
    async def scenario() -> None:
        first, second = entries
        release = asyncio.Event()
        worker = FakeTuiSession(
            first,
            [
                [release, TurnFinished(reply="round one", files=())],
                [TurnFinished(reply="round two", files=())],
            ],
        )
        reviewer = FakeTuiSession(
            first, [[TurnFinished(reply=CONTINUE_REPLY, files=())], [TurnFinished(reply=ACHIEVED_REPLY, files=())]]
        )
        app = make_app(
            tmp_path,
            {"gpt-6-luna": worker},
            first,
            second,
            reviewer_factory=lambda entry, tools: reviewer,
        )
        async with app.run_test() as pilot:
            await start_goal(app, pilot, "/goal build the feature")
            await wait_until(lambda: app.turn_running, pilot)
            await type_text(pilot, "also add tests")
            await pilot.press("enter")
            await wait_until(lambda: "steering [1]" in queue_text(app), pilot)
            assert app.query_one("#queue-view").region.bottom == app.query_one("#composer").region.y
            # Up recalls the pending steering back into the draft for editing.
            await pilot.press("up")
            assert app.query_one("#input", TextArea).text == "also add tests"
            assert queue_text(app) == ""
            await pilot.press("enter")
            release.set()
            await wait_until(lambda: len(worker.turn_texts) == 2, pilot)
            assert "also add tests" in worker.turn_texts[1]
            assert (
                worker.turn_texts[1].index("also add tests")
                < worker.turn_texts[1].index("Goal reminder")
            )
            await wait_goal_status(app, pilot, "achieved")

    asyncio.run(scenario())

def test_goal_ctrl_c_pauses_then_resume_completes(tmp_path: Path,entries) -> None:
    async def scenario() -> None:
        first, second = entries
        worker = FakeTuiSession(
            first,
            [
                [WaitCancel(), TurnCancelled(files=(FileChange("x.md", "created"),))],
                [TurnFinished(reply="resumed work", files=())],
            ],
        )
        reviewer = FakeTuiSession(first, [[TurnFinished(reply=ACHIEVED_REPLY, files=())]])
        app = make_app(
            tmp_path,
            {"gpt-6-luna": worker},
            first,
            second,
            reviewer_factory=lambda entry, tools: reviewer,
        )
        async with app.run_test() as pilot:
            await start_goal(app, pilot, "/goal long running objective")
            await wait_until(lambda: app.turn_running, pilot)
            # turn_running flips before the goal worker coroutine runs its
            # first step; ctrl+c before that pauses between steps and no
            # worker turn (no files note) ever happens
            await wait_until(lambda: worker.turn_texts, pilot)
            await pilot.press("ctrl+c")
            await wait_goal_status(app, pilot, "paused")
            assert status_text(app) == "Goal paused · ctrl+c again to quit"
            # Cancel the double-ctrl+c exit window, then the status row
            # shows the paused goal again.
            await pilot.press("escape")
            assert status_text(app).startswith("goal paused (0/8, user_interrupted)")
            assert "goal paused (user_interrupted)" in transcript(app)
            assert "Changed 1 file\n  │ A  x.md" in transcript(app)
            await submit_and_wait_idle(app, pilot, "/goal resume")
            await wait_goal_status(app, pilot, "achieved")
            # The interrupted round 1 never completed; the resume starts
            # round 2, which reaches the criteria.
            assert "goal achieved · 2/8 rounds" in transcript(app)

    asyncio.run(scenario())

def test_goal_ctrl_c_during_check_pauses_and_resume_reruns_verification(
    tmp_path: Path,entries
) -> None:
    """ctrl+c while a deterministic check is still running kills that command's
    process group and pauses the goal; /goal resume then re-runs the
    verification of the already finished worker round instead of spending a
    new one."""

    async def scenario() -> None:
        first, second = entries
        workspace = tmp_path / "ws"
        worker = FakeTuiSession(first, [[TurnFinished(reply="did work", files=())]])
        app = make_app(tmp_path, {"gpt-6-luna": worker}, first, second)
        async with app.run_test() as pilot:
            check = shell_command(
                "if [ -f pass ]; then exit 0; else echo $$ > check.pid; sleep 20; fi",
                "if (Test-Path pass) {exit 0}; Set-Content -Encoding ascii check.pid $PID; sleep 20",
            )
            await start_goal(
                app, pilot, f'/goal --check "{check}" --no-review wait for the pass file'
            )
            await wait_until(
                lambda: (workspace / "check.pid").exists()
                and app._chat.goal_check_progress == (1, 1),
                pilot,
            )
            pid = int((workspace / "check.pid").read_text())
            assert "goal 1/8 · verifying (check 1/1) · ctrl+c pause" in status_text(app)
            assert status_text(app)[0] in SPINNER_FRAMES
            await wait_until(lambda: "0:01 · goal" in status_text(app), pilot)
            await pilot.press("ctrl+c")
            await wait_goal_status(app, pilot, "paused")
            snapshot = app._chat.goal_snapshot
            assert snapshot.stop_reason == "user_interrupted"
            assert snapshot.completed_rounds == 0
            assert "goal paused (user_interrupted)" in transcript(app)
            _wait_pid_gone(pid)  # the interrupted check left nothing behind
            await pilot.press("escape")
            paused = status_text(app)
            assert "/goal resume" in paused and paused[0] not in SPINNER_FRAMES
            assert app._activity_timer is None
            # Nothing else happened while paused: the resume only re-verifies.
            (workspace / "pass").write_text("ok\n", encoding="utf-8")
            await submit_and_wait_idle(app, pilot, "/goal resume")
            await wait_goal_status(app, pilot, "achieved")
            assert len(worker.turn_texts) == 1
            assert "goal achieved · 1/8 rounds" in transcript(app)
            assert "✓ check [1/1]" in transcript(app) and "· ok ·" in transcript(app)

    asyncio.run(scenario())

def test_goal_status_after_resume_drops_stale_stop_reason(
    tmp_path: Path,entries
) -> None:
    """/goal status while the resumed verification runs reports the running
    state only: the pause reason was cleared by /goal resume."""

    async def scenario() -> None:
        first, second = entries
        workspace = tmp_path / "ws"
        worker = FakeTuiSession(first, [[TurnFinished(reply="did work", files=())]])
        app = make_app(tmp_path, {"gpt-6-luna": worker}, first, second)
        async with app.run_test() as pilot:
            check = shell_command(
                "if [ -f pass ]; then echo $$ > resume.pid;"
                " while [ ! -f done ]; do sleep 0.05; done; exit 0;"
                " else echo $$ > check.pid; sleep 20; fi",
                "if (Test-Path pass) {Set-Content -Encoding ascii resume.pid $PID; while (!(Test-Path done)) { Start-Sleep -Milliseconds 50 }; exit 0}; Set-Content -Encoding ascii check.pid $PID; sleep 20",
            )
            await start_goal(
                app, pilot, f'/goal --check "{check}" --no-review wait for the pass file'
            )
            await wait_until(
                lambda: (workspace / "check.pid").exists()
                and app._chat.goal_check_progress == (1, 1),
                pilot,
            )
            pid = int((workspace / "check.pid").read_text())
            await pilot.press("ctrl+c")
            await wait_goal_status(app, pilot, "paused")
            assert app._chat.goal_snapshot.stop_reason == "user_interrupted"
            _wait_pid_gone(pid)
            await pilot.press("escape")
            (workspace / "pass").write_text("ok\n", encoding="utf-8")
            await type_text(pilot, "/goal resume")
            await pilot.press("enter")
            # The re-run check waits for `done`, so the resumed verification
            # stays observable while it is running.
            await wait_until(
                lambda: (workspace / "resume.pid").exists()
                and app._chat.goal_snapshot.status == "verifying",
                pilot,
            )
            assert app._chat.goal_snapshot.stop_reason is None
            await type_text(pilot, "/goal status")
            await pilot.press("enter")
            await wait_until(lambda: "Goal status" in transcript(app), pilot)
            lines = transcript(app).splitlines()
            state = next(line for line in lines if line.strip().startswith("State"))
            assert "Verifying" in state
            assert not any(line.strip().startswith("Stop reason") for line in lines)
            (workspace / "done").write_text("ok\n", encoding="utf-8")
            await wait_goal_status(app, pilot, "achieved")
            assert len(worker.turn_texts) == 1

    asyncio.run(scenario())

def test_goal_steering_beats_premature_achieved(tmp_path: Path,entries) -> None:
    """A round whose review passes must not finish the goal while a steering
    note typed during it is still waiting: the note gets its own round."""

    async def scenario() -> None:
        first, second = entries
        release = asyncio.Event()
        worker = FakeTuiSession(
            first,
            [
                [release, TurnFinished(reply="round one", files=())],
                [TurnFinished(reply="round two", files=())],
            ],
        )
        reviewer = FakeTuiSession(
            first,
            [[TurnFinished(reply=ACHIEVED_REPLY, files=())] for _ in range(2)],
        )
        app = make_app(
            tmp_path,
            {"gpt-6-luna": worker},
            first,
            second,
            reviewer_factory=lambda entry, tools: reviewer,
        )
        async with app.run_test() as pilot:
            await start_goal(app, pilot, "/goal build the feature")
            await wait_until(lambda: app.turn_running, pilot)
            await type_text(pilot, "also add tests")
            await pilot.press("enter")
            await wait_until(lambda: "steering [1]" in queue_text(app), pilot)
            release.set()
            await wait_goal_status(app, pilot, "achieved")
            assert len(worker.turn_texts) == 2
            assert "also add tests" in worker.turn_texts[1]
            text = transcript(app)
            assert text.index("✓ review [achieved] · goal met") < text.index("goal round 2/8")
            assert "steering applied: also add tests" in text
            assert "goal achieved · 2/8 rounds" in text

    asyncio.run(scenario())

def test_goal_budget_stop_then_extend_resume(tmp_path: Path,entries) -> None:
    async def scenario() -> None:
        first, second = entries
        workspace = tmp_path / "ws"
        worker = FakeTuiSession(
            first,
            [
                [TurnFinished(reply="tried once", files=())],
                [TurnFinished(reply="tried twice", files=())],
            ],
        )
        app = make_app(tmp_path, {"gpt-6-luna": worker}, first, second)
        async with app.run_test() as pilot:
            await start_goal(
                app,
                pilot,
                '/goal --check "test -f marker.txt" --no-review --max-rounds 1'
                " --max-stalls 5 make the marker",
            )
            await wait_goal_status(app, pilot, "paused")
            snapshot = app._chat.goal_snapshot
            assert snapshot.stop_reason == "max_rounds_reached"
            assert "✗ check [1/1] test -f marker.txt · exit 1" in transcript(app)
            assert "goal paused (max_rounds_reached)" in transcript(app)
            # The parameterless resume is rejected with the extension hint.
            await type_text(pilot, "/goal resume")
            await pilot.press("enter")
            await wait_until(lambda: "max_rounds" in transcript(app), pilot)
            assert app._chat.goal_snapshot.status == "paused"
            # Extend the budget and make the check pass this time.
            (workspace / "marker.txt").write_text("ok\n", encoding="utf-8")
            await submit_and_wait_idle(app, pilot, "/goal resume --max-rounds 3")
            await wait_goal_status(app, pilot, "achieved")
            assert "goal achieved · 2/3 rounds" in transcript(app)


    # ---- filtering switches --------------------------------------------------------------

    asyncio.run(scenario())

def test_goal_final_only_hides_ok_rows_keeps_failures(tmp_path: Path,entries) -> None:
    async def scenario() -> None:
        first, second = entries
        worker = FakeTuiSession(first, [[TurnFinished(reply="did work", files=())]])
        app = make_app(tmp_path, {"gpt-6-luna": worker}, first, second)
        async with app.run_test() as pilot:
            await pilot.press("ctrl+t")
            await start_goal(
                app,
                pilot,
                '/goal --check "echo OK-OUT" --check "echo FAIL-OUT; exit 1" --no-review'
                " --max-rounds 1 final only",
            )
            await wait_goal_status(app, pilot, "paused")
            text = transcript(app)
            # The passing check row is process detail; the failing one is not.
            assert "check [1/2]" not in text
            assert "✗ check [2/2] echo FAIL-OUT; exit 1 · exit 1" in text
            assert "stdout:" not in text  # output needs ctrl+o
            assert status_text(app).startswith("goal paused (1/1, max_rounds_reached)")

    asyncio.run(scenario())

def test_goal_tool_detail_prints_check_output(tmp_path: Path,entries) -> None:
    async def scenario() -> None:
        first, second = entries
        worker = FakeTuiSession(first, [[TurnFinished(reply="did work", files=())]])
        app = make_app(tmp_path, {"gpt-6-luna": worker}, first, second)
        async with app.run_test() as pilot:
            await pilot.press("ctrl+o")
            # The printed marker is assembled by the shell, so it can only
            # reach the transcript through the check's captured output.
            check_cmd = shell_command(
                "printf 'DETAIL-%s\\n' MARKER",
                "Write-Output ('DETAIL-{0}' -f 'MARKER')",
            )
            await start_goal(
                app,
                pilot,
                f'/goal --check "{check_cmd}" --no-review --max-rounds 1 detail on',
            )
            await wait_goal_status(app, pilot, "achieved")
            text = transcript(app)
            assert "✓ check [1/1]" in text and "· ok ·" in text
            assert "stdout:" in text and "DETAIL-MARKER" in text


    # ---- status / clear / session switch / parse errors ------------------------------

    asyncio.run(scenario())

def test_goal_status_pause_clear(tmp_path: Path,entries) -> None:
    async def scenario() -> None:
        first, second = entries
        worker = FakeTuiSession(first, [[WaitCancel(), TurnCancelled(files=())]])
        app = make_app(tmp_path, {"gpt-6-luna": worker}, first, second)
        async with app.run_test() as pilot:
            await start_goal(
                app,
                pilot,
                '/goal --check "test -f marker.txt" keep the status target fresh',
            )
            await wait_until(lambda: app.turn_running, pilot)
            # /goal status works while the goal is running and lists the checks.
            await type_text(pilot, "/goal status")
            await pilot.press("enter")
            await wait_until(lambda: "Goal status" in transcript(app), pilot)
            lines = transcript(app).splitlines()
            state = next(line for line in lines if line.strip().startswith("State"))
            criteria = next(line for line in lines if line.strip().startswith("Criteria"))
            check = next(line for line in lines if line.strip().startswith("Check 1"))
            assert state.index("Working") == criteria.index("1 check") == check.index("test -f")
            assert "1 check · Reviewer on" in criteria
            # /goal pause stops the loop gracefully.
            await submit_and_wait_idle(app, pilot, "/goal pause")
            await wait_goal_status(app, pilot, "paused")
            assert app._chat.goal_snapshot.stop_reason == "user_paused"
            # /goal clear resets to idle.
            await submit_and_wait_idle(app, pilot, "/goal clear")
            assert app._chat.goal_snapshot is None
            assert "goal cleared" in transcript(app)

    asyncio.run(scenario())

def test_goal_cleared_with_session_switch(tmp_path: Path,entries) -> None:
    async def scenario() -> None:
        first, second = entries
        worker = FakeTuiSession(first, [[WaitCancel(), TurnCancelled(files=())]])
        app = make_app(tmp_path, {"gpt-6-luna": worker}, first, second)
        async with app.run_test() as pilot:
            await start_goal(app, pilot, "/goal switch me")
            await wait_until(lambda: app.turn_running, pilot)
            await pilot.press("ctrl+c")
            await wait_goal_status(app, pilot, "paused")
            await pilot.press("escape")
            await submit_and_wait_idle(app, pilot, "/new")
            assert app._chat.goal_snapshot is None
            assert "goal cleared with session switch." in transcript(app)

    asyncio.run(scenario())

def test_goal_parse_errors_keep_state(tmp_path: Path,entries) -> None:
    async def scenario() -> None:
        first, second = entries
        worker = FakeTuiSession(first, [])
        app = make_app(tmp_path, {"gpt-6-luna": worker}, first, second)
        async with app.run_test() as pilot:
            await type_text(pilot, "/goal --no-review")
            await pilot.press("enter")
            await wait_until(lambda: "an objective is required" in transcript(app), pilot)
            await type_text(pilot, "/goal --bogus x")
            await pilot.press("enter")
            await wait_until(lambda: "unknown option --bogus" in transcript(app), pilot)
            await type_text(pilot, "/goal --max-rounds 99 do it")
            await pilot.press("enter")
            await wait_until(lambda: "max_rounds" in transcript(app), pilot)
            assert app._chat.goal_snapshot is None

    asyncio.run(scenario())

def test_goal_rejects_second_goal(tmp_path: Path,entries) -> None:
    async def scenario() -> None:
        first, second = entries
        worker = FakeTuiSession(first, [[WaitCancel(), TurnCancelled(files=())]])
        app = make_app(tmp_path, {"gpt-6-luna": worker}, first, second)
        async with app.run_test() as pilot:
            await start_goal(app, pilot, "/goal first objective")
            await wait_until(lambda: app.turn_running, pilot)
            await type_text(pilot, "/goal second objective")
            await pilot.press("enter")
            await wait_until(lambda: "already active" in transcript(app), pilot)
            assert app._chat.goal_snapshot.status == "working"

    asyncio.run(scenario())

def test_goal_session_info_shows_goal_line(tmp_path: Path,entries) -> None:
    async def scenario() -> None:
        first, second = entries
        worker = FakeTuiSession(first, [[TurnFinished(reply="done", files=())]])
        reviewer = FakeTuiSession(first, [[TurnFinished(reply=ACHIEVED_REPLY, files=())]])
        app = make_app(
            tmp_path,
            {"gpt-6-luna": worker},
            first,
            second,
            reviewer_factory=lambda entry, tools: reviewer,
        )
        async with app.run_test() as pilot:
            await start_goal(app, pilot, "/goal quick one")
            await wait_goal_status(app, pilot, "achieved")
            assert ("Goal", "Achieved · Round 1/8") in app._session_info()

    asyncio.run(scenario())


# ---- status row width ------------------------------------------------------------------


def _status_view(
    status: str, *, width: int, verify_phase: Any = None, thinking: bool = False
) -> str:
    """The status text for a running goal with a worker/tool-less session."""
    snapshot = GoalSnapshot(
        goal_id="g-0123456789ab",
        objective="o",
        criteria=GoalCriteria(),
        budget=GoalBudget(),
        status=status,
        verify_phase=verify_phase,
        current_round=2,
        completed_rounds=1,
        consecutive_stalls=0,
        active_elapsed_seconds=1.0,
        stop_reason="user_interrupted" if status == "paused" else None,
        pending_steering=(),
        steering_history=(),
        rounds=(),
        total_files=(),
        last_feedback=None,
    )
    chat = SimpleNamespace(
        goal_snapshot=snapshot,
        stopping=False,
        # a paused goal shows its row only while no manual turn owns it
        turn_running=status in ("working", "verifying"),
        goal_check_progress=(1, 2),
        streaming_thinking=thinking,
    )
    return goal_status_view(chat, width=width)[0]


def test_goal_status_view_keeps_key_hints_when_narrow() -> None:
    """The status text gives up detail before it gives up the ctrl+c / resume
    hint; an unknown width (0) renders the most detailed form."""
    assert (
        _status_view("verifying", width=80, verify_phase="checks")
        == "goal 2/8 · verifying (check 1/2) · ctrl+c pause"
    )
    assert (
        _status_view("verifying", width=40, verify_phase="checks")
        == "goal 2/8 · verifying · ctrl+c pause"
    )
    # The phase can drop out, leaving the full key hint.
    assert _status_view("verifying", width=31, verify_phase="checks") == (
        "goal 2/8 · ctrl+c pause"
    )
    assert _status_view("verifying", width=30, verify_phase="checks") == (
        "goal 2/8 · ctrl+c pause"
    )
    assert (
        _status_view("verifying", width=0, verify_phase="reviewer")
        == "goal 2/8 · verifying (reviewer…) · ctrl+c pause"
    )
    assert _status_view("working", width=80) == "goal 2/8 · running… · ctrl+c pause"
    assert _status_view("working", width=80, thinking=True) == (
        "goal 2/8 · thinking… · ctrl+c pause"
    )
    assert (
        _status_view("paused", width=80)
        == "goal paused (1/8, user_interrupted) · /goal resume · /goal clear"
    )
    assert _status_view("paused", width=40) == "goal paused (1/8) · /goal resume"
    assert _status_view("paused", width=30) == "goal paused 1/8 · /goal resume"
    # Below every variant the shortest one is still the most useful.
    assert _status_view("paused", width=20) == "goal paused · /goal resume"


def test_goal_status_row_adapts_to_narrow_terminal(tmp_path: Path,entries) -> None:
    """The narrow paused row drops its reason and clear hint and keeps /goal resume."""

    async def scenario() -> None:
        first, second = entries
        worker = FakeTuiSession(first, [[WaitCancel(), TurnCancelled(files=())]])
        app = make_app(tmp_path, {"gpt-6-luna": worker}, first, second)
        async with app.run_test(size=(45, 24)) as pilot:
            await start_goal(app, pilot, "/goal narrow terminal")
            await wait_until(lambda: app.turn_running, pilot)
            assert status_text(app).endswith("goal 1/8 · running… · ctrl+c pause")
            await pilot.press("ctrl+c")
            await wait_goal_status(app, pilot, "paused")
            await pilot.press("escape")
            assert status_text(app) == "goal paused (0/8) · /goal resume"

    asyncio.run(scenario())
