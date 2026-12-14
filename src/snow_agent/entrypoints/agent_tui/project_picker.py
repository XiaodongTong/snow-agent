"""The searchable /project card and workspace switch."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from threading import Event
from typing import Any

from rich.cells import cell_len
from rich.style import Style
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Input, OptionList, Static

from ...core.agent_capability_tools import AgentTools
from ...core.agent_projects import (
    RepoStatus,
    current_project,
    is_project,
    load_projects,
    read_repo_statuses,
)
from ...core.errors import SnowError
from .inline_card import InlineCardScreen, PickerList, PickerOption
from .palette import SNOW_COLORS
from .presentation import heading, muted
from .status import SPINNER_FRAMES, STATUS_TICK_SECONDS, fast_branch, workspace_path_label
from .tool_detail import clip_cells

_STANDALONE = "Standalone workspace"
_CHEVRON_TOP = "╲"
_CHEVRON_BOTTOM = "╱"
_RULE = "┈"
_RULE_STYLE = Style(color="#3A465C")


def _plain(value: str) -> str:
    return " ".join(value.splitlines()).replace("\t", " ")


def status_badge(status: RepoStatus) -> Text:
    """Branch, a clean or dirty mark, and ahead/behind versus the recorded upstream."""
    badge = Text(status.branch or "HEAD", style=SNOW_COLORS["secondary"])
    if status.dirty > 0:
        badge.append(f" ○ +{status.dirty}", style=SNOW_COLORS["warning"])
    else:
        badge.append(" ●", style=SNOW_COLORS["success"])
    movement = []
    if status.ahead > 0:
        movement.append(f"↑{status.ahead}")
    if status.behind > 0:
        movement.append(f"↓{status.behind}")
    if movement:
        badge.append(" " + " ".join(movement), style=SNOW_COLORS["warning"])
    return badge


def _fit_detail(indent: str, path: str, badge: Text, width: int) -> Text:
    """Path on the left of the second line; Git status stays at the right edge."""
    line = Text(indent)
    available = max(0, width - line.cell_len)
    badge = badge.copy()
    badge_width = badge.cell_len
    if badge_width <= 0:
        shown = path if cell_len(path) <= available else clip_cells(path, available, from_left=True)
        line.append_text(muted(shown))
        return line
    if badge_width > available:
        line.append(clip_cells(badge.plain, available), style=SNOW_COLORS["secondary"])
        return line
    path_width = available - badge_width - 2
    if path and path_width >= 1:
        shown = path if cell_len(path) <= path_width else clip_cells(
            path, path_width, from_left=True
        )
        line.append_text(muted(shown))
        line.append(" " * (width - line.cell_len - badge_width))
        line.append_text(badge)
        return line
    line.append(" " * (available - badge_width))
    line.append_text(badge)
    return line


def _gutter(char: str, highlighted: bool) -> Text:
    """Two cells. The selected chevron's point sits on the boundary between the lines."""
    if highlighted:
        return Text(f"{char} ", style=f"bold {SNOW_COLORS['accent']}")
    return Text("  ")


def _rule(width: int) -> Text:
    inset = 2
    line = Text(" " * min(inset, max(0, width)))
    if width > inset:
        line.append(_RULE * (width - inset), style=_RULE_STYLE)
    return line


def render_project_row(
    name: str,
    path: str,
    badge: Text,
    *,
    width: int,
    current: bool,
    highlighted: bool,
) -> Text:
    """Name, then path with Git status. The selection point is between those lines."""
    width = max(1, width)
    name, path = _plain(name), _plain(path)
    top = _gutter(_CHEVRON_TOP, highlighted)
    bottom = _gutter(_CHEVRON_BOTTOM, highlighted)
    first = top.copy()
    first.append_text(heading("✓ ") if current else Text("  "))
    name_budget = max(0, width - first.cell_len)
    shown_name = name if cell_len(name) <= name_budget else clip_cells(name, name_budget)
    first.append(shown_name, style="bold" if highlighted else "")
    detail = _fit_detail("  ", path, badge, max(1, width - bottom.cell_len))
    second = bottom.copy()
    second.append_text(detail)
    first.append("\n")
    first.append_text(second)
    first.append("\n")
    first.append_text(_rule(width))
    return first


def _describe(paths: list[Path]) -> tuple[dict[Path, str], dict[Path, str]]:
    home = Path.home().resolve()
    return (
        {path: workspace_path_label(path, home=home) for path in paths},
        {path: fast_branch(path) for path in paths},
    )


class ProjectOption(PickerOption):
    def __init__(self, name: str, path_label: str, badge: Text, *, current: bool) -> None:
        self._name = name
        self._path_label = path_label
        self._badge = badge
        self._current = current
        super().__init__(self.row(80, highlighted=False))

    def row(self, width: int, *, highlighted: bool) -> Text:
        return render_project_row(
            self._name,
            self._path_label,
            self._badge,
            width=width,
            current=self._current,
            highlighted=highlighted,
        )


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
        self._branches: dict[Path, str] = {}
        self._statuses: dict[Path, RepoStatus] = {}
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
            self._statuses = {}
            self._populate(preferred=self._highlighted())
            self._spin()
        self.run_worker(self._load(refresh))

    def _spin(self) -> None:
        if not self._loading or not self.is_mounted:
            return
        frame = SPINNER_FRAMES[self._frame % len(SPINNER_FRAMES)]
        self._frame += 1
        self.query_one("#project-status", Static).update(f"{frame} Loading projects…")

    def _alive(self) -> bool:
        return self.is_mounted and not self._cancelled.is_set()

    async def _load(self, refresh: bool) -> None:
        timer = self.set_interval(STATUS_TICK_SECONDS, self._spin)
        message: str | None = None
        try:
            try:
                projects, saved = await asyncio.to_thread(
                    load_projects, self._workspace, refresh=refresh, cancelled=self._cancelled
                )
            except OSError:
                message = "Could not scan projects. Press ctrl+r to retry."
            else:
                if not self._alive():
                    return
                labels, branches = await asyncio.to_thread(_describe, projects)
                if not self._alive():
                    return
                self._labels = labels
                self._branches = branches
                self._populate(preferred=self._highlighted())
                if projects:
                    statuses = await asyncio.to_thread(
                        read_repo_statuses, tuple(projects), self._cancelled
                    )
                    if not self._alive():
                        return
                    self._statuses = statuses
                    self._populate(preferred=self._highlighted())
                if not saved:
                    message = "Could not save project cache."
                else:
                    message = "" if projects else "No Git projects found."
        finally:
            self._loading = False
            timer.stop()
        if message is not None and self._alive():
            self.query_one("#project-status", Static).update(message)

    def _badge(self, path: Path) -> Text:
        status = self._statuses.get(path)
        if status is not None:
            return status_badge(status)
        branch = self._branches.get(path, "")
        if not branch or path == self._standalone:
            return Text("")
        return Text(branch, style=SNOW_COLORS["secondary"])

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
            name = _plain(_STANDALONE if path == self._standalone else path.name)
            label = self._labels.get(path) or workspace_path_label(path)
            if query and not any(query in s.casefold() for s in (name, label, str(path))):
                continue
            if path == preferred:
                selected = len(options)
            self._matches.append(path)
            options.append(
                ProjectOption(name, label, self._badge(path), current=path == self._current)
            )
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
