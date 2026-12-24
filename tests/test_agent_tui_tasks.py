"""Chat task commands against the local task store, without launching an agent."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from textual.containers import VerticalScroll
from textual.widgets import Static

from _agent_tui_harness import (
    FakeTuiSession,
    assert_inline_card,
    make_app,
    make_entries,
    transcript,
    wait_until,
)
from snow_agent.core import delegation, services, task_archive, task_ipc
from snow_agent.core.task_store import TaskStore
from snow_agent.entrypoints.agent_tui.inline_card import PickerList
from snow_agent.entrypoints.agent_tui.task_commands import parse_submission
from snow_agent.entrypoints.agent_tui.task_picker import task_rows
from test_agent_tui_plan_mode import enter_plan_mode, make_plan_app


@pytest.fixture
def chat(tmp_path: Path, snow_config: Path):
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [])
    app = make_app(tmp_path, {first.id: session}, first, second)
    yield app
    assert session.turn_texts == []


async def send(app, pilot, draft):
    app._input.set_draft(draft)
    await pilot.pause()
    await pilot.press("enter")


def content(app, selector):
    return str(app.screen.query_one(selector, Static).content)


def seed(path, name):
    return delegation.submit_task(
        cwd=str(path),
        agent="snow",
        workflow="free",
        input_text=name,
        title=name,
        idempotency_key=name,
    )["task_id"]


def test_parse_submission():
    task = '修改  "a b" 的参数 --workflow free ' + "检查" * 30
    request = parse_submission(f"codex --model test --reasoning high {task}")
    assert request == {
        "agent": "codex",
        "model": "test",
        "reasoning": "high",
        "title": " ".join(task.split())[:48] + "…",
        "task": task,
    }
    assert parse_submission("snow -- --model is text")["task"] == "--model is text"
    for invalid in (
        "",
        "codex",
        "codex --model",
        "codex --model --reasoning high fix",
        "codex --model a --model b fix",
        "codex --unsupported x",
        "snow --workflow free",
    ):
        with pytest.raises(ValueError):
            parse_submission(invalid)


def test_incomplete_task_prints_usage_without_delegating_or_chatting(chat, monkeypatch):
    def unexpected_submit(**kwargs):
        pytest.fail("Incomplete /task reached the delegation service")

    monkeypatch.setattr(services, "submit_delegation", unexpected_submit)

    async def scenario():
        async with chat.run_test() as pilot:
            for draft in (
                "/task", "/task codex", "/task codex    ", "/task 修复登录",
                "/task fix login", "/task snow --workflow free", "/task codex --model",
            ):
                await send(chat, pilot, draft)
                assert transcript(chat).rstrip().splitlines()[-2:] == [
                    f"❯ {draft.rstrip()}", "  ⎿  Usage: /task <agent> <prompt>",
                ]
                assert chat._input.text == draft
                assert not chat.turn_running

    asyncio.run(scenario())


def test_submit_and_inspect_latest_and_explicit_id(chat, monkeypatch, tmp_path):
    monkeypatch.setattr("snow_agent.core.daemon_state.running_pid", lambda _base: 1)
    app = chat

    async def scenario():
        async with app.run_test(size=(92, 25)) as pilot:
            await send(app, pilot, '/task codex --model test --reasoning high 修复  "a b"')
            await wait_until(lambda: "Task submitted" in transcript(app), pilot)
            store = TaskStore()
            (first,) = store.list_tasks()
            assert first["project_key"] == str(app.workspace_path)
            assert first["task_id"] in transcript(app)
            assert first["title"] == '修复 "a b"'
            assert first["workflow"] == "coding"
            assert Path(first["input_path"]).read_text() == '修复  "a b"'
            assert app._input.text == ""
            await send(app, pilot, "/task snow --workflow free 分析项目")
            await wait_until(lambda: "分析项目" in transcript(app), pilot)
            latest = store.list_tasks()[-1]
            assert latest["workflow"] == "free"
            seed(tmp_path, "another project")
            await send(app, pilot, "/task-show")
            await wait_until(lambda: latest["task_id"] in content(app, "#task-body"), pilot)
            await pilot.press("escape")
            assert latest["task_id"] in transcript(app)
            await send(app, pilot, "/task-show " + first["task_id"])
            await wait_until(lambda: "test (high)" in content(app, "#task-body"), pilot)
            assert first["task_id"] in content(app, "#task-body")
            await pilot.press("ctrl+c")
            assert app._input.has_focus

    asyncio.run(scenario())


def test_submit_and_query_errors_keep_chat_usable(tmp_path, snow_config):
    app = make_plan_app(tmp_path)

    async def scenario():
        async with app.run_test() as pilot:
            await send(app, pilot, "/task codex")
            assert "Usage: /task" in transcript(app)
            await send(app, pilot, "/task codex fix")
            await wait_until(lambda: "daemon_not_running" in transcript(app), pilot)
            assert "daemon start" in transcript(app)
            assert app._input.text == "/task codex fix"
            await send(app, pilot, "/task-history typo")
            assert "Usage: /task-history" in transcript(app)
            await send(app, pilot, "/task-show")
            await wait_until(lambda: "task_not_found" in content(app, "#task-note"), pilot)
            await pilot.press("ctrl+c")
            await enter_plan_mode(app, pilot)
            await send(app, pilot, "/task")
            assert transcript(app).rstrip().endswith("⎿  Usage: /task <agent> <prompt>")
            await send(app, pilot, "/task snow fix")
            assert "Plan is read-only" in transcript(app)
            await send(app, pilot, "/task-list")
            await wait_until(lambda: "No tasks" in content(app, "#task-note"), pilot)
            await pilot.press("escape")
            assert app._input.has_focus

    asyncio.run(scenario())


def test_task_menu_paging_refresh_and_back(chat, tmp_path):
    app = chat
    ids = [seed(app.workspace_path, f"task {index}") for index in range(12)]
    other = seed(tmp_path, "different workspace")

    async def scenario():
        async with app.run_test(size=(90, 25)) as pilot:
            app._input.set_draft("/task")
            await pilot.pause()
            menu = str(app.query_one("#command-menu", Static).content)
            assert all(cmd in menu for cmd in ("/task-list", "/task-show", "/task-history"))
            await pilot.press("down", "enter")
            picker = app.screen.query_one(PickerList)
            await wait_until(lambda: picker.option_count == 10, pilot)
            await pilot.press("right")
            await wait_until(lambda: picker.option_count == 2, pilot)
            assert "page 2" in content(app, "#task-title")
            await pilot.press("down", "enter")
            await wait_until(lambda: ids[-1] in content(app, "#task-body"), pilot)
            TaskStore().set_blocked(ids[-1], "agent_failed", {"message": "try again [test]"})
            await pilot.press("r")
            await wait_until(lambda: "try again [test]" in content(app, "#task-body"), pilot)
            await pilot.resize_terminal(54, 15)
            await pilot.pause()
            assert_inline_card(app)
            scroll = app.screen.query_one(VerticalScroll)
            await pilot.press("down")
            await wait_until(lambda: scroll.scroll_y > 0, pilot)
            await pilot.press("ctrl+c")
            assert picker.has_focus and picker.highlighted == 1
            await pilot.press("left")
            await wait_until(lambda: picker.option_count == 10, pilot)
            await pilot.press("escape")
            assert app._input.has_focus
            await send(app, pilot, "/task-list all")
            picker = app.screen.query_one(PickerList)
            await wait_until(lambda: picker.option_count == 10, pilot)
            await pilot.press("right")
            await wait_until(lambda: picker.option_count == 2, pilot)
            assert picker.get_option_at_index(1).id == other
            await pilot.press("escape")
            assert other in transcript(app)

    asyncio.run(scenario())


def test_history_and_local_report_survive_archive(chat, tmp_path):
    app = chat
    cwd = str(app.workspace_path)
    store = TaskStore()
    seed(app.workspace_path, "still queued")
    done = seed(app.workspace_path, "report")
    store.update_task(done, state="running", stage="implement")
    task_ipc.submit_local_report(done, "done", summary="Done [OK]")
    assert "summary" not in services.show_delegation(done)
    assert services.local_task_detail(cwd=cwd)["summary"] == "Done [OK]"
    task_archive.archive_task(store, store.get_task(done))
    assert services.local_task_detail(cwd=cwd)["summary"] == "Done [OK]"
    cancelled = seed(tmp_path, "cancelled elsewhere")
    store.mark_terminal(cancelled, "cancelled")

    async def scenario():
        async with app.run_test() as pilot:
            await send(app, pilot, "/task-history")
            picker = app.screen.query_one(PickerList)
            await wait_until(lambda: picker.option_count == 1, pilot)
            assert picker.get_option_at_index(0).id == done
            await pilot.press("enter")
            await wait_until(lambda: "Done [OK]" in content(app, "#task-body"), pilot)
            await pilot.press("escape", "ctrl+c")
            await send(app, pilot, "/task-history all")
            picker = app.screen.query_one(PickerList)
            await wait_until(lambda: picker.option_count == 2, pilot)
            assert picker.get_option_at_index(0).id == cancelled
            await pilot.press("escape")

    asyncio.run(scenario())


def test_detail_includes_validation_and_commits():
    rows = task_rows(
        {
            "task_id": "t-1234567890abcdef",
            "state": "completed",
            "agent": "codex",
            "workflow": "coding",
            "project": "/project",
            "delivery": [{"branch": "main"}],
            "validation": [{"status": "passed", "summary": "3 checks"}],
            "commits": [{"repo": "/project", "head": "123abc"}],
        }
    )
    text = "\n".join(row.plain for row in rows)
    assert "passed 3 checks" in text and "main" in text and "123abc" in text


def test_task_detail_instruction_summary(tmp_path, snow_config):
    task_id = seed(tmp_path, "append")
    services.append_delegation(task_id, message="private-marker")
    rendered = "\n".join(row.plain for row in task_rows(services.show_delegation(task_id)))
    assert "1 total, 1 pending" in rendered and "private-marker" not in rendered
