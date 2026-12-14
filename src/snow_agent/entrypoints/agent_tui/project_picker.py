"""The searchable /project card and workspace switch."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from threading import Event
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Input, OptionList, Static

from ...core.agent_capability_tools import AgentTools
from ...core.agent_projects import current_project, is_project, load_projects
from ...core.errors import SnowError
from .inline_card import InlineCardScreen, PickerList, PickerOption
from .presentation import heading, muted
from .status import SPINNER_FRAMES, STATUS_TICK_SECONDS, fast_branch, workspace_path_label

_STANDALONE = "Standalone workspace"


class ProjectPickerScreen(InlineCardScreen):
    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
        Binding("ctrl+r", "rescan", "Refresh", priority=True),
    ]

    def __init__(
        self, workspace: Path, standalone: Path | None, cancel_exit_window: Callable[[], None]
    ) -> None:
        super().__init__(cancel_exit_window)
        self._workspace = workspace
        self._current = current_project(workspace) or workspace
        self._standalone = standalone
        self._labels: dict[Path, str] = {}
        self._matches: list[Path] = []
        self._cancelled = Event()
        self._loading = False
        self._frame = 0

    def compose(self) -> ComposeResult:
        count = Static("", id="project-count", classes="card-count", markup=False)
        with Vertical(id="project-picker", classes="inline-card"):
            with Horizontal(classes="card-header"):
                yield Static("Switch project", classes="card-title", markup=False)
                yield count
            field = Input(
                placeholder="Filter by name or path…", id="project-search", classes="card-field"
            )
            field.cursor_blink = False
            yield field
            yield PickerList(id="project-options", counter=count, noun="workspaces")
            yield Static("", id="project-status", classes="card-hint", markup=False)
            hint = heading("ctrl+r refresh")
            hint.append_text(muted(" · ↑/↓ select · enter switch · esc cancel"))
            yield Static(hint, classes="card-hint", markup=False)

    def on_mount(self) -> None:
        self.query_one(Input).focus()
        self._populate()
        self._start_load(refresh=False)

    def on_unmount(self) -> None:
        self._cancelled.set()

    def action_rescan(self) -> None:
        self._cancel_exit_window()
        self._start_load(refresh=True)

    def _start_load(self, *, refresh: bool) -> None:
        if self._loading:
            return
        self._loading = True
        if refresh:
            self._spin()
        self.run_worker(self._load(refresh))

    def _spin(self) -> None:
        frame = SPINNER_FRAMES[self._frame % len(SPINNER_FRAMES)]
        self._frame += 1
        self.query_one("#project-status", Static).update(f"{frame} Loading projects…")

    async def _load(self, refresh: bool) -> None:
        timer = self.set_interval(STATUS_TICK_SECONDS, self._spin)
        status = self.query_one("#project-status", Static)
        try:
            projects, saved = await asyncio.to_thread(
                load_projects, self._workspace, refresh=refresh, cancelled=self._cancelled
            )
        except OSError:
            status.update("Could not scan projects. Press ctrl+r to retry.")
        else:
            home = Path.home().resolve()
            self._labels = {path: workspace_path_label(path, home=home) for path in projects}
            self._populate(preferred=self._highlighted())
            if not saved:
                status.update("Could not save project cache.")
            else:
                status.update("" if projects else "No Git projects found.")
        finally:
            self._loading = False
            timer.stop()

    def _highlighted(self) -> Path | None:
        index = self.query_one(PickerList).highlighted
        return self._matches[index] if index is not None else None

    def _populate(self, preferred: Path | None = None) -> None:
        query = self.query_one(Input).value.strip().casefold()
        options = []
        self._matches = []
        selected = None
        for path in dict.fromkeys([self._current, self._standalone, *self._labels]):
            if path is None:
                continue
            name = _STANDALONE if path == self._standalone else path.name
            label = self._labels.get(path) or workspace_path_label(path)
            if query and not any(query in s.casefold() for s in (name, label, str(path))):
                continue
            title = heading("✓ ") if path == self._current else Text("  ")
            title.append(" ".join(name.splitlines()).replace("\t", " "))
            title.append_text(muted(f"  {label}"))
            if path == preferred:
                selected = len(options)
            self._matches.append(path)
            options.append(PickerOption(title))
        self.query_one(PickerList).set_rows(
            options, selected=selected, empty="No matching projects"
        )

    def on_input_changed(self, event: Input.Changed) -> None:
        self._populate()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self._select()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self._select()

    def _select(self) -> None:
        path = self._highlighted()
        if path is not None:
            self.dismiss(None if path == self._current else path)

    def action_cancel(self) -> None:
        self._cancel_exit_window()
        self.dismiss(None)


class ProjectCommand:
    def __init__(self, app: Any) -> None:
        self._app = app
        self._standalone: Path | None = None

    def run(self, argument: str) -> None:
        app = self._app
        if app._session_commands.switch_blocked("switch projects"):
            return
        app._input.set_draft("")
        if argument:
            app._writer.post_line("Usage: /project", "error")
            return
        if current_project(app.workspace_path) is None:
            self._standalone = app.workspace_path
        elif self._standalone and (
            not self._standalone.is_dir() or current_project(self._standalone) is not None
        ):
            self._standalone = None
        app.push_screen(
            ProjectPickerScreen(app.workspace_path, self._standalone, app.cancel_exit_window),
            self._picked,
        )

    def _picked(self, path: Path | None) -> None:
        app = self._app
        app._input.focus()
        if path is None or app._session_commands.switch_blocked("switch projects"):
            return
        try:
            if path != self._standalone and not is_project(path):
                raise SnowError("project_missing", "Project unavailable. Use /project to refresh.")
            tools = AgentTools(path, model_config_path=app._config_path)
            if app._chat.after_subagent_shutdown(lambda: self._picked(path)):
                return
            app._chat.start_new_session(tools=tools)
        except SnowError as err:
            message = app._session_commands.command_error_text(err, "/project")
            app._writer.post_line(message, "error")
            return
        app._plan.unmount()
        app._tools = tools
        app._plan.mount()
        app._workspace = tools.root
        app._workspace_path_label = workspace_path_label(tools.root)
        app._branch = fast_branch(tools.root)
        app._check_branch()
        app._input.reset_recall()
        app._session_changed()
        app._screen_reset.start()
