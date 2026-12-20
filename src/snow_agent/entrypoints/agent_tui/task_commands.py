"""Local task delegation and browsing from the chat composer."""

from __future__ import annotations

import asyncio
import re
import sqlite3
from typing import Any

from rich.text import Text

from ...core import services
from ...core.agent_adapters import adapter_registry
from ...core.agent_plan import PLAN
from ...core.delegation import MAX_TITLE_LENGTH
from ...core.errors import SnowError
from .commands import TASK_USAGE
from .presentation import muted
from .task_picker import TaskScreen


class IncompleteTask(ValueError):
    """The draft still needs a delegation target or a prompt."""

    def __init__(self) -> None:
        super().__init__(f"Usage: {TASK_USAGE}")


def parse_submission(argument: str) -> dict[str, str]:
    """Parse leading options only. Quotes, flags and spacing in TEXT are literal."""
    words = argument.split(None, 1)
    if len(words) < 2 or words[0] not in adapter_registry():
        raise IncompleteTask()
    agent, text = words
    options = {}
    while text.startswith("--"):
        flag, *rest = text.split(None, 1)
        if flag == "--":
            text = rest[0] if rest else ""
            break
        if flag not in ("--model", "--reasoning", "--workflow"):
            raise ValueError(f"Unknown option {flag}. Usage: {TASK_USAGE}")
        key = flag[2:]
        if key in options:
            raise ValueError(f"Duplicate option {flag}.")
        if not rest:
            raise IncompleteTask()
        if rest[0].startswith("--"):
            raise ValueError(f"{flag} needs a value. Usage: {TASK_USAGE}")
        value, *remaining = rest[0].split(None, 1)
        options[key] = value
        text = remaining[0] if remaining else ""
    if not text:
        raise IncompleteTask()
    title = " ".join(text.split())
    if len(title) > MAX_TITLE_LENGTH:
        title = title[: MAX_TITLE_LENGTH - 1].rstrip() + "…"
    return {"agent": agent, "task": text, "title": title, **options}


def submit_task(app: Any, argument: str) -> None:
    try:
        params = parse_submission(argument)
    except IncompleteTask as err:
        app._writer.post_result(f"❯ /task {argument}".rstrip(), [muted(f"⎿  {err}")])
        return
    except ValueError as err:
        app._writer.post_line(str(err), "error")
        return
    if app._chat.mode == PLAN:
        app._writer.post_line("Plan is read-only. Use shift+tab to delegate in Auto.", "error")
        return
    cwd = app.workspace_path
    draft = app._input.draft
    app._input.set_draft("")

    async def submit() -> None:
        try:
            result = await asyncio.to_thread(services.submit_delegation, cwd=str(cwd), **params)
        except (SnowError, OSError, sqlite3.Error) as err:
            message = (
                app._session_commands.command_error_text(err, "/task")
                if isinstance(err, SnowError)
                else "Could not save the task. Check local storage."
            )
            app._writer.post_line(message, "error")
            if not app._input.draft and app.workspace_path == cwd:
                app._input.set_draft(draft)
            return
        task_id = result["task_id"]
        rows = [
            Text(f"{result['title']} · {result['agent']} · {result['workflow']}"),
            Text(f"{result['project']} · /task-show {task_id}"),
        ]
        if result.get("workspace_occupied"):
            rows.extend(Text(step) for step in result.get("next_steps", []))
        app._writer.post_result(f"Task submitted · {task_id}", rows)

    app.run_worker(submit())


def browse_tasks(app: Any, view: str, argument: str) -> None:
    if view == "show":
        if argument and not re.fullmatch(r"t-[0-9a-f]{16}", argument):
            app._writer.post_line("Usage: /task-show [ID] · find IDs in /task-list", "error")
            return
    elif argument not in ("", "all"):
        command = "/task-list" if view == "queue" else "/task-history"
        app._writer.post_line(f"Usage: {command} [all]", "error")
        return

    def closed(result: tuple[str, list[Text]] | None) -> None:
        if result:
            app._writer.post_result(*result)
        app._input.focus()

    app._input.set_draft("")
    app.push_screen(
        TaskScreen(view, argument, str(app.workspace_path), app.cancel_exit_window), closed
    )
