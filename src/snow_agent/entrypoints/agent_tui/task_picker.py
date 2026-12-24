"""Inline queue, history and refreshable task details."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable
from datetime import datetime
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import OptionList, Static

from ...core import services
from ...core.errors import SnowError
from ...core.model_selection import list_model_label
from .inline_card import InlineCardScreen, PickerList, PickerOption
from .presentation import detail_rows, muted


def task_rows(task: dict[str, Any]) -> list[Text]:
    """Only show recorded results. Some archived tasks have no report."""
    fields = [
        ("ID", task["task_id"]),
        ("Status", task["state"]),
        ("Stage", task.get("stage")),
        ("Agent", task["agent"]),
        ("Model", list_model_label(task)),
        ("Workflow", task["workflow"]),
        ("Project", task["project"]),
        ("Plan", task.get("source_path")),
    ]
    addenda = task.get("addenda") or {}
    if addenda.get("count"):
        fields.append(("Addenda", f"{addenda['count']} total, {addenda['pending']} pending"))
    for target in task.get("delivery") or []:
        branch = target.get("branch")
        if target.get("repo") and target["repo"] != task["project"]:
            branch = f"{branch} · {target['repo']}"
        fields.append(("Branch", branch))
        fields.append(("Delivered", target.get("landed_head")))
        fields.append(("Pending", target.get("pending_reason")))
    for key, label in (("started_at", "Started"), ("terminal_at", "Ended")):
        if stamp := task.get(key):
            try:
                stamp = datetime.fromisoformat(stamp).astimezone().strftime("%Y-%m-%d %H:%M")
            except ValueError:
                pass
            fields.append((label, stamp))
    if task.get("state") == "queued":
        fields.append(("Position", task.get("queue_position")))
    fields.append(("Blocked by", task.get("blocked_by")))
    if error := task.get("error"):
        fields.append(("Error", error.get("code")))
        if error.get("message") != error.get("code"):
            fields.append(("Reason", error.get("message")))
    fields.append(("Summary", task.get("summary")))
    for run in task.get("validation") or []:
        check = run.get("summary") or " ".join(run.get("argv") or [])
        fields.append(("Tests", f"{run.get('status', 'recorded')} {check}".strip()))
    for key, label in (("preflight_commits", "Preflight"), ("commits", "Commit")):
        for item in task.get(key) or []:
            result = "no change" if item.get("no_change") else item["head"]
            fields.append((label, f"{result} · {item['repo']}"))
    if task["state"] not in ("completed", "cancelled"):
        for step in task.get("next_steps") or []:
            fields.append(("Progress", step))
    return detail_rows(
        (key, str(value)) for key, value in fields if value is not None and value != ""
    )


class TaskScreen(InlineCardScreen):
    """Keep the cursor stack and selected option while inspecting one task."""

    CSS = (
        InlineCardScreen.CSS
        + """
    #task-scroll { height: auto; max-height: 60vh; scrollbar-size: 0 0; }
    #task-body { height: auto; }
    #task-title { height: 1; text-wrap: nowrap; text-overflow: ellipsis; }
    """
    )
    BINDINGS = [
        Binding("escape", "back", "Back"),
        Binding("left", "page(-1)", "Previous page"),
        Binding("right", "page(1)", "Next page"),
        Binding("r", "reload", "Refresh"),
    ]

    def __init__(
        self, view: str, argument: str, cwd: str, cancel_exit_window: Callable[[], None]
    ) -> None:
        super().__init__(cancel_exit_window)
        self._view = view
        self._cwd = cwd
        self._all = argument == "all"
        self._task_id = (argument or None) if view == "show" else None
        self._cursors: list[str | None] = [None]
        self._next: str | None = None
        self._tasks: list[dict[str, Any]] = []
        self._fetching = False
        self._detail: tuple[str, list[Text]] | None = None

    def compose(self) -> ComposeResult:
        with Vertical(classes="inline-card"):
            with Horizontal(classes="card-header"):
                yield Static("Tasks", id="task-title", classes="card-title", markup=False)
                counter = Static("", classes="card-count", markup=False)
                yield counter
            yield PickerList(id="task-options", counter=counter, noun="tasks")
            with VerticalScroll(id="task-scroll"):
                yield Static("", id="task-body", markup=False)
            yield Static("", id="task-note", markup=False)
            yield Static("", id="task-hint", classes="card-hint", markup=False)

    def on_mount(self) -> None:
        self.query_one("#task-scroll").display = False
        self.action_reload()

    def _load(self, cursors: list[str | None]) -> None:
        if self._fetching:
            return
        self._fetching = True
        self.query_one("#task-note", Static).update(muted("Loading…"))
        self.run_worker(self._fetch(cursors))

    async def _fetch(self, cursors: list[str | None]) -> None:
        note = self.query_one("#task-note", Static)
        try:
            if self._view == "show" or self._task_id:
                task = await asyncio.to_thread(
                    services.local_task_detail, cwd=self._cwd, task_id=self._task_id
                )
                self._task_id = task["task_id"]
                self._detail = (task.get("title") or task["task_id"], task_rows(task))
            else:
                page = await asyncio.to_thread(
                    services.list_delegations,
                    view=self._view,
                    cursor=cursors[-1],
                    cwd=None if self._all else self._cwd,
                )
                self._tasks = page["tasks"]
                self._next = page["pagination"].get("next_cursor")
                picker = self.query_one(PickerList)
                selection = picker.highlighted if cursors == self._cursors else 0
                self._cursors = cursors
                picker.set_rows(
                    [
                        PickerOption(
                            task.get("title") or task["task_id"],
                            id=task["task_id"],
                            details=(
                                (task["state"], 9),
                                (task["agent"], 12),
                                (task["task_id"], 18),
                            ),
                        )
                        for task in self._tasks
                    ],
                    selected=selection,
                    empty="0 tasks",
                )
            note.update("")
            self._display_view()
        except (SnowError, OSError, sqlite3.Error) as err:
            if self._detail is None and self._view != "show":
                self._task_id = None
            message = (
                f"error[{err.code}]: {err.message} {' '.join(err.next_steps)}"
                if isinstance(err, SnowError)
                else "Could not read local task storage."
            )
            note.update(message)
            self.query_one("#task-hint", Static).update("r retry · esc back")
        finally:
            self._fetching = False

    def _page_title(self) -> str:
        label = "Task queue" if self._view == "queue" else "Task history"
        scope = "all workspaces" if self._all else "this workspace"
        more = " →" if self._next else ""
        return f"{label} · page {len(self._cursors)}{more} · {scope}"

    def _display_view(self) -> None:
        picker = self.query_one(PickerList)
        scroll = self.query_one("#task-scroll", VerticalScroll)
        picker.display = picker.counter.display = self._detail is None
        scroll.display = self._detail is not None
        if self._detail:
            title, rows = self._detail
            self.query_one("#task-body", Static).update(Text("\n").join(rows))
            hint = "↑/↓ scroll · r refresh · esc back"
            scroll.focus()
        else:
            title = self._page_title()
            hint = "↑/↓ select · enter details · ←/→ page · r refresh · esc close"
            if not self._tasks:
                self.query_one("#task-note", Static).update(muted("No tasks on this page."))
            picker.focus()
        self.query_one("#task-title", Static).update(title)
        self.query_one("#task-hint", Static).update(hint)

    def action_reload(self) -> None:
        self._load(self._cursors)

    def action_page(self, direction: int) -> None:
        if self._detail:
            return
        if direction > 0 and self._next:
            self._load([*self._cursors, self._next])
        elif direction < 0 and len(self._cursors) > 1:
            self._load(self._cursors[:-1])

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if not self._fetching and not self._detail:
            self.query_one("#task-scroll", VerticalScroll).scroll_home(animate=False)
            self._task_id = event.option.id
            self.action_reload()

    def action_back(self) -> None:
        if self._detail and self._view != "show":
            self.workers.cancel_node(self)
            self._fetching = False
            self._detail = None
            self._task_id = None
            self.query_one("#task-note", Static).update("")
            self._display_view()
            return
        if not self._detail and self._tasks:
            rows = [
                Text(f"{t['task_id']}  {t['state']}  {t['agent']}  {t.get('title') or '--'}")
                for t in self._tasks
            ]
            self.dismiss((self._page_title(), rows))
        else:
            self.dismiss(self._detail)
