"""Inline chat composition: transcript into the scrollback, small live region.

The app never owns the screen: it runs inline and finalizes transcript output
into the terminal's normal buffer via ``write_transcript``, so the terminal's
own scrollback handles history. Only a small live region at the end of the
buffer belongs to the app: recent output, pending previews, draft input,
activity and workspace information.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from time import monotonic
from typing import Any

from rich.cells import cell_len
from rich.style import Style
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.color import Color, ColorParseError
from textual.containers import Horizontal
from textual.widgets import Static

from ...core.agent_buddies import (
    DEFAULT_NAME,
    buddy_by_name,
    buddy_thinking,
    load_active_buddies,
    load_buddies,
    save_active_buddies,
)
from ...core.agent_decisions import load_decision_model
from ...core.agent_images import images_of, prompt_tail
from ...core.agent_input_history import append_input_history, load_input_history
from ...core.agent_plan import PLAN
from ...core.agent_runtime import SessionSwitched, TurnCommitted, WorktreeChanged
from ...core.agent_usage import resolve_context_window
from ...core.errors import SnowError
from ...core.model_transport import prepare_model_sdk
from .background_ui import post_orphaned_bg_note, refresh_bg_strip, run_bg_command
from .buddy_model_flow import BuddyModelFlow
from .command_output import format_queue_preview, format_usage_detail
from .commands import CHAT_COMMANDS, side_command
from .connect_flow import ConnectFlow
from .decision_setup import _default_decision_catalog_loader
from .exit_keys import _EXIT_CONFIRM_TEXT, _EXIT_WINDOW_SECONDS
from .goal_commands import goal_info_line, goal_steering_lines, run_goal_command
from .inline_resize import InlineResizeCoordinator, sync_app_cursor
from .input import ChatInput
from .live_chat import BackgroundExitScreen
from .model_flow import ModelFlow
from .palette import (
    SNOW_INLINE_THEME_NAME,
    build_textual_inline_theme,
    default_transcript_palette,
)
from .pickers import (
    HelpScreen,
    HistorySearchScreen,
)
from .plan_mode import PlanModeHost
from .presentation import (
    intensity_label,
    model_label,
    model_name,
    muted,
    worktree_branch_label,
)
from .project_picker import ProjectCommand
from .provider_setup import (
    _default_catalog_loader,
    _default_model_lister,
    _default_provider_saver,
)
from .screen_reset import ScreenReset
from .search_setup import (
    SearchServices,
    _default_search_adder,
    _default_search_default_setter,
    _default_search_lister,
    _default_search_remover,
)
from .session import ChatSession
from .session_commands import SessionCommands
from .side_questions import SideQuestions
from .skill_commands import run_skill_command, skill_candidates
from .status import (
    SPINNER_FRAMES,
    STATUS_TICK_SECONDS,
    activity_prefix,
    activity_status,
    current_branch,
    fast_branch,
    status_metadata,
    workspace_path_label,
)
from .task_commands import browse_tasks, submit_task
from .terminal import build_inline_driver
from .tool_detail import clip_cells
from .transcript import TranscriptWriter
from .turn_tail import TurnTail
from .worktree_commands import format_exit_worktree_note, handle_worktree_command


def _default_models_path() -> Path:
    """The models.yaml location without ``--config``: the
    ``SNOW_AGENT_CONFIG_DIR`` directory when set, else ``~/.snow-agent``.
    """
    from ...core.agent_models import MODELS_FILENAME
    from ...core.config import ConfigStore

    return ConfigStore().base_dir / MODELS_FILENAME


class AgentTuiApp(App[None]):
    """Interactive conversation with the built-in agent loop, run inline."""

    ENABLE_COMMAND_PALETTE = False

    #: No blank line before the live region: padding would make the exit path
    #: eat transcript lines instead of erasing only the region.
    INLINE_PADDING = 0

    def _build_driver(
        self, headless: bool, inline: bool, mouse: bool, size: tuple[int, int] | None
    ) -> Any:
        # Textual hard-codes the inline driver when running inline; swap in
        # the stdout/EOF/IME-aware inline variant.
        if headless or not inline:
            return super()._build_driver(headless, inline, mouse, size)
        from textual import constants

        return build_inline_driver(
            self, debug=constants.DEBUG, mouse=mouse, size=size
        )

    CSS = """
    Screen {
        height: auto;
        background: ansi_default;
        scrollbar-size: 0 0;
        &:inline {
            border-top: none;
            border-bottom: none;
        }
    }
    #side-questions {
        height: auto;
        text-wrap: nowrap;
        background: transparent;
    }
    #bg-view, #queue-view {
        height: auto;
        color: $secondary;
        background: transparent;
        padding: 0 2;
        display: none;
    }
    #command-menu {
        height: auto;
        background: transparent;
        border-left: solid $border-blurred;
        padding: 0 1;
        display: none;
    }
    #composer {
        height: auto;
        background: transparent;
        border-top: solid $border-blurred;
        border-bottom: solid $border-blurred;
        padding: 0 1;
    }
    #input-prompt {
        width: 2;
        height: 1;
        color: $accent;
        text-style: bold;
    }
    #input {
        width: 1fr;
        height: auto;
        min-height: 1;
        border: none;
        background: transparent;
        padding: 0;
        scrollbar-size: 0 0;
    }
    #input .text-area--cursor-line {
        background: transparent;
    }
    #input .text-area--placeholder {
        color: $text-muted;
    }
    #status, #status-model, #workspace, #bg-view, #queue-view, #command-menu {
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }
    #status {
        height: 1;
        padding: 0 1;
        color: $text-muted;
    }
    #status.status-busy {
        color: $secondary;
    }
    #status.status-paused {
        color: $warning;
    }
    #status.status-error {
        color: $error;
    }
    #status.status-exit {
        color: $warning;
        text-style: bold;
    }
    #status-model {
        width: auto;
        height: 1;
    }
    #context-row {
        height: 1;
        padding: 0 1;
    }
    #workspace {
        width: 1fr;
        height: 1;
        color: $text-muted;
    }
    """

    BINDINGS = [
        Binding("ctrl+c", "chat_ctrl_c", "Stop/Quit", show=True, priority=True),
        Binding("ctrl+o", "toggle_tool_detail", "Tool detail", show=False),
        Binding("ctrl+t", "toggle_view", "Final only", show=False),
    ]

    def __init__(
        self,
        *,
        runtime: Any = None,
        entries: Any = (),
        entry: Any = None,
        tools: Any = None,
        workspace: Path | None = None,
        session_factory: Any = None,
        thinking: Any = None,
        config_path: Path | None = None,
        persistence: Any = None,
        initial_history: Any = (),
        reviewer_factory: Any = None,
        initial_turns: Any = (),
        total_turns: int = 0,
        startup_notes: Any = (),
        default_model_id: str | None = None,
        catalog_loader: Callable[[], Any] = _default_catalog_loader,
        model_lister: Callable[..., Any] = _default_model_lister,
        provider_saver: Callable[..., Any] = _default_provider_saver,
        decision_catalog_loader: Callable[[], Any] = _default_decision_catalog_loader,
        search_lister: Callable[[], dict[str, Any]] = _default_search_lister,
        search_adder: Callable[[str, str], dict[str, Any]] = _default_search_adder,
        search_default_setter: Callable[[str], dict[str, Any]] = _default_search_default_setter,
        search_remover: Callable[[str], dict[str, Any]] = _default_search_remover,
    ) -> None:
        super().__init__()
        self.register_theme(build_textual_inline_theme())
        self.theme = SNOW_INLINE_THEME_NAME
        if runtime is not None:
            info = runtime.info
            self._entries = tuple(runtime.entries)
            self._workspace = info.cwd
            self._config_path = (
                Path(runtime.config_path)
                if runtime.config_path is not None
                else _default_models_path()
            )
            self._initial_turns = tuple(info.turns)
            self._total_turns = int(info.total_turns)
            self._startup_notes = tuple(info.notes)
            self._default_model_id = runtime.default_model_id
            has_persistence = runtime.persistent
        else:
            self._entries = tuple(entries)
            resolved_root = getattr(tools, "root", None)
            self._workspace = (
                resolved_root
                if isinstance(resolved_root, Path)
                else Path(workspace or Path.cwd()).resolve()
            )
            self._config_path = (
                Path(config_path) if config_path is not None else _default_models_path()
            )
            self._initial_turns = tuple(initial_turns)
            self._total_turns = int(total_turns)
            self._startup_notes = tuple(startup_notes)
            self._default_model_id = default_model_id
            has_persistence = persistence is not None
        self._workspace_path_label = workspace_path_label(self._workspace)
        self._branch = fast_branch(self._workspace)
        self._catalog_loader = catalog_loader
        self._model_lister = model_lister
        self._provider_saver = provider_saver
        self._decision_catalog_loader = decision_catalog_loader
        self._search_services = SearchServices(
            search_lister, search_adder, search_default_setter, search_remover
        )
        # The activity row only takes a row while it has something to say.
        self._status_widget = Static("", id="status", markup=False)
        self._status_widget.display = False
        self._status_model_widget = Static("", id="status-model", markup=False)
        self._workspace_widget = Static("", id="workspace", markup=False)
        self._status_text = ""
        self._status_class = "status-idle"
        self._active_since: float | None = None
        self._bg_since: float | None = None
        self._activity_timer: Any = None
        self._sdk_protocol: str | None = None
        self._bg_view = Static("", id="bg-view", markup=False)
        self._queue_view = Static("", id="queue-view", markup=False)
        self._command_menu = Static("", id="command-menu", markup=False)
        self._input = ChatInput(self, self._command_menu, id="input")
        self._input.load_history(load_input_history(self._workspace))
        self._composer = Horizontal(
            Static("❯", id="input-prompt", markup=False), self._input, id="composer"
        )
        self._transcript_chunks: list[str] = []
        self._turn_tail = TurnTail(
            self.write_transcript_or_sink, self._page_budget, self._theme_style,
            self._sync_cursor, redraw_session=self._redraw_session_for_detail,
        )
        self._writer = TranscriptWriter(
            self._turn_tail.emit,
            width=max(1, self.size.width),
            palette=self._transcript_palette(),
        )
        self._turn_tail.attach(self._writer)
        self._writer.on_banner = self._turn_tail.show_banner
        self._writer.on_thinking = self._turn_tail.handle_thinking
        self._writer.on_tool_event = self._turn_tail.handle_tool_event
        self._writer.on_tool_activity = self._turn_tail.handle_tool_activity
        self._writer.on_activity_settle = self._turn_tail.settle_activity
        self._writer.on_steer_row = self._turn_tail.show_steer
        self._writer.on_steer_settled = self._turn_tail.settle_steers
        self._chat = ChatSession(
            entry,
            tools,
            thinking,
            session_factory,
            runtime=runtime,
            presentation=self._writer,
            changed=self._session_changed,
            exit_chat=self.exit,
            persistence=persistence,
            initial_history=tuple(initial_history),
            reviewer_session_factory=reviewer_factory,
            transcript=self._turn_tail if has_persistence else None,
            entries=self._entries,
            config_path=self._config_path,
            default_model_id=self._default_model_id,
            initial_turns=self._initial_turns,
            total_turns=self._total_turns,
            startup_notes=self._startup_notes,
        )
        self.can_background_exit = self._chat.hosted
        self._side = SideQuestions(self)
        if self._chat.hosted:
            self._chat.runtime.on_side = self._side.join
        self._restore_buddies()
        self._plan = PlanModeHost(self)
        self._chat.on_interaction = self._plan.open_request
        self._chat.on_worktree_changed = self._on_worktree_changed
        self._buddy_event_unsubscribe = self._chat.runtime.subscribe(self._on_buddy_runtime_event)
        self._writer.on_card = self._plan.before_card
        self._exit_window_open = False
        self._exit_worktree_noted = False
        self._exit_prompt_text = _EXIT_CONFIRM_TEXT
        self._exit_timer: Any = None
        self._screen_reset = ScreenReset(self)
        self._resize_coordinator = InlineResizeCoordinator(self)
        self._model_flow = ModelFlow(self)
        self._buddy_model_flow = BuddyModelFlow(self)
        self._connect_flow = ConnectFlow(self)
        self._session_commands = SessionCommands(self)
        self._project_command = ProjectCommand(self)

    # ---- session and state properties ---------------------------------------

    @property
    def turn_running(self) -> bool:
        """Whether a turn is currently running."""
        return self._chat.turn_running

    @property
    def request_paused(self) -> bool:
        """Only a model limit needs a second enter to steer."""
        return self._chat.request_paused and self._chat.pending_request.recovery is not None

    @property
    def resetting_viewport(self) -> bool:
        return self._screen_reset.pending

    @property
    def queued_messages(self) -> tuple[str, ...]:
        """Pending inbox texts in priority order (steers first) - back-compat."""
        return self._chat.queued_messages

    @property
    def pending_items(self) -> tuple[Any, ...]:
        """The pending steer and queue items in consumption priority order."""
        return self._chat.pending_items

    @property
    def pending_steers(self) -> tuple[Any, ...]:
        """The pending mid-turn steer items."""
        return self._chat.pending_steers

    @property
    def pending_queues(self) -> tuple[Any, ...]:
        """The pending follow-up queue items."""
        return self._chat.pending_queues

    @property
    def queue_paused(self) -> bool:
        """Whether deliveries are paused after a stop or failure."""
        return self._chat.queue_paused

    @property
    def current_entry(self) -> Any:
        """The model entry the active session talks to."""
        return self._chat.entry

    @property
    def current_thinking(self) -> Any:
        """The thinking intensity applied to the active session."""
        return self._chat.thinking

    @property
    def workspace_path(self) -> Path:
        """Resolved absolute path of the active tool workspace."""
        return self._workspace

    @property
    def transcript_text(self) -> str:
        """Every emitted transcript chunk in order; the headless test sink."""
        return "".join(self._transcript_chunks)

    def header_text(self) -> str:
        """The banner's model line: the model and the intensity in use."""
        return model_label(self.current_entry, self.current_thinking)

    def _session_info(self) -> list[tuple[str, str]]:
        entry = self.current_entry
        info = [
            ("Model", entry.id),
            ("Provider", entry.display_provider),
            ("Protocol", entry.protocol),
            ("Workspace", str(self._workspace)),
        ]
        wt = self._chat.worktree
        if wt is not None and wt.managed:
            info.append(("Worktree", f"{wt.name} ({wt.branch})"))
        if self.current_thinking is not None:
            info.append(("Thinking", self.current_thinking.label.removeprefix("thinking: ")))
        info.append(("Mode", self._chat.mode.title()))
        sid = self._chat.session_id
        if sid is not None:
            state = f"{self._chat.turn_count} turns" if self._chat.persisted else "Unsaved"
            info.append(("Session ID", f"{sid} · {state}"))
        views = []
        if self._writer.final_only:
            views.append("Final only")
        if self._writer.tool_detail:
            views.append("Tool detail")
        if views:
            info.append(("View", " · ".join(views)))
        goal_line = goal_info_line(self._chat)
        if goal_line:
            info.append(("Goal", goal_line))
        bg_count = self._chat.background_running_count
        if bg_count:
            info.append(("Background", f"{bg_count} running (/bg)"))
        return info

    # ---- layout -----------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield self._turn_tail
        yield self._side.view
        yield self._bg_view
        yield self._queue_view
        yield self._command_menu
        yield self._composer
        yield self._status_widget
        with Horizontal(id="context-row"):
            yield self._workspace_widget
            yield self._status_model_widget

    def on_mount(self) -> None:
        self._chat.attach_loop()
        self._writer.width = max(1, self.size.width)
        self._input.focus()
        self._update_status()
        self._update_status_model()
        self._check_branch()
        self.set_interval(2, self._check_branch)
        self._writer.visual_thinking = not self.is_headless
        self._print_banner()
        unfinished = self._chat.runtime.info.unfinished
        if self._initial_turns or unfinished:
            self._session_commands.replay(
                self._session_commands.current_session_id() or "",
                self._initial_turns,
                total_turns=self._total_turns,
                model_id=self.current_entry.id,
                unfinished=unfinished,
            )
        for note in self._startup_notes:
            self._writer.post_line(note, "note")
        post_orphaned_bg_note(self._chat, self._writer)
        self.call_after_refresh(self._preload_model_sdk)
        self._chat.retry_model_request(automatic=True)

    def _preload_model_sdk(self) -> None:
        protocol = self.current_entry.protocol
        if protocol != self._sdk_protocol:
            self._sdk_protocol = protocol
            # A failed warm-up must not close chat. The request retries the import.
            self.run_worker(prepare_model_sdk(protocol), exit_on_error=False)

    def _print_banner(self, notes: Any = ()) -> None:
        from ... import __version__

        self._writer.reset_screen()
        self._writer.banner(
            f"snow-agent {__version__}",
            self.header_text(),
            workspace=self._workspace_path_label,
            branch=worktree_branch_label(self._branch, self._chat.worktree),
        )
        for note in notes:
            self._writer.post_line(note, "note")

    def _refresh_banner(self) -> None:
        from ... import __version__

        chunk = self._writer.banner_chunk(
            f"snow-agent {__version__}",
            self.header_text(),
            workspace=self._workspace_path_label,
            branch=worktree_branch_label(self._branch, self._chat.worktree),
        )
        previous = self._turn_tail.update_banner(chunk)
        if self.is_headless and previous:
            # A detail redraw can combine the banner and older turns into one chunk.
            for index in reversed(range(len(self._transcript_chunks))):
                part = self._transcript_chunks[index]
                if part.startswith(previous):
                    self._transcript_chunks[index] = chunk + part[len(previous):]
                    break

    async def on_unmount(self) -> None:
        if self._activity_timer is not None:
            self._activity_timer.stop()
        self._screen_reset.stop()
        self._resize_coordinator.stop()
        if self._post_exit_worktree_note():
            self._turn_tail.flush()
        await self._chat.shutdown()

    def _begin_terminal_resize(self) -> None:
        self._resize_coordinator.begin_pending()

    def _commit_terminal_resize(self, driver: Any) -> None:
        self._resize_coordinator.schedule_commit(driver)

    def _display(self, screen: Any, renderable: Any) -> None:
        self._resize_coordinator.display(screen, renderable, super()._display)

    def _on_terminal_supports_synchronized_output(self, _message: Any) -> None:
        """Take the terminal's mode 2026 report for the inline driver as well.

        Textual keeps synchronized output for full-screen apps. An inline
        frame carries the cursor through the region's top-left, where a
        terminal draws the IME composition; presented as one update, the
        cursor stays where it was parked for the whole frame.
        """
        self._sync_available = True

    def on_resize(self, event: Any) -> None:
        self._resize_coordinator.on_app_resize(event)

    def _check_branch(self) -> None:
        self.run_worker(self._refresh_branch, group="workspace-branch", exclusive=True)

    async def _refresh_branch(self) -> None:
        branch = await asyncio.to_thread(current_branch, self._workspace)
        if branch != self._branch:
            self._branch = branch
            self._update_status_model()

    # ---- transcript output ----------------------------------------------------
    #
    # Inline mechanics: from the parked cursor back to the region's top-left,
    # print the chunk with each row clearing its line, and repaint the region
    # in the same write, which ends at the parked cursor again. No erase to
    # the screen end: a full page turns it into a full clear, which tmux keeps
    # in its scrollback. UI thread only.

    def write_transcript_or_sink(self, chunk: str) -> None:
        """TranscriptWriter emit sink: print live inline, buffer headless only.

        The terminal's scrollback owns the history, so the chunk buffer (the
        ``transcript_text`` test sink) only fills when there is no live driver
        to print to, i.e. in headless pilot runs.
        """
        self.print_visible(chunk)

    def print_visible(self, chunk: str) -> None:
        driver = self._driver
        if driver is None or self.is_headless or self._closed or not self._running:
            self._transcript_chunks.append(chunk)
            return
        self.write_transcript(chunk)

    def write_transcript(self, chunk: str, *, refresh: bool = True) -> None:
        """Write a newline-terminated chunk above the live region (UI thread)."""
        self._resize_coordinator.write_transcript(chunk, refresh=refresh)

    def _page_budget(self) -> int:
        used = 1  # the context row
        for widget in (
            self._side.view,
            self._bg_view,
            self._queue_view,
            self._command_menu,
            self._composer,
            self._status_widget,
        ):
            if widget.display:
                used += widget.region.height
        return max(0, self.size.height - used)

    def fit_page(self) -> None:
        self._turn_tail.fit()
        self.call_after_refresh(self._turn_tail.fit)

    def _sync_cursor(self) -> None:
        """Park the terminal cursor on the active input row after a shape change."""
        sync_app_cursor(self)

    def _theme_style(self, name: str, *, dim: bool = False) -> Style | None:
        """One theme CSS variable as a rich Style (dim fallback when unset)."""
        variables = self.get_css_variables()
        base = (variables.get(name) or "").split()[0]
        try:
            color = Color.parse(base)
            rich_color = None if color.auto else color.rich_color
        except (ColorParseError, ValueError):
            rich_color = None
        if rich_color is None:
            return Style(dim=True) if dim else None
        return Style(color=rich_color, dim=dim)

    def _transcript_palette(self) -> Any:
        """Restrained, terminal-native transcript palette."""
        return default_transcript_palette()

    # ---- status rows ----------------------------------------------------------

    def _update_status(self, *, width: int | None = None) -> None:
        if self.turn_running and self._active_since is None:
            elapsed = getattr(self._chat, "turn_elapsed", None)
            self._active_since = (
                monotonic() - float(elapsed) if elapsed is not None else monotonic()
            )
        elif not self.turn_running:
            self._active_since = None
        bg_running = self._chat.background_running_count > 0
        if bg_running and self._bg_since is None:
            self._bg_since = monotonic()
        elif not bg_running:
            self._bg_since = None
        columns = self.size.width if width is None else width
        exit_prompt = self._exit_prompt_text if self._exit_window_open else None
        text, state_class = activity_status(
            self._chat, max(1, columns - 2 - cell_len(self._activity_prefix())), exit_prompt,
        )
        if state_class != self._status_class:
            self._status_widget.remove_class(self._status_class)
            self._status_widget.add_class(state_class)
            self._status_class = state_class
        self._status_text = text
        need_timer = (state_class == "status-busy" and self._active_since is not None) or bg_running
        if need_timer:
            if self._activity_timer is None:
                self._activity_timer = self.set_interval(STATUS_TICK_SECONDS, self._render_status)
        elif self._activity_timer is not None:
            self._activity_timer.stop()
            self._activity_timer = None
        self._render_status(columns)
        shown = bool(text)
        if self._status_widget.display != shown:
            self._status_widget.display = shown
            self.fit_page()

    def _activity_prefix(self) -> str:
        if self._active_since is None:
            return ""
        elapsed = monotonic() - self._active_since
        goal_elapsed = self._chat.goal_active_elapsed
        return activity_prefix(elapsed, elapsed if goal_elapsed is None else goal_elapsed)

    def _render_status(self, width: int | None = None) -> None:
        prefix = self._activity_prefix() if self._status_class == "status-busy" else ""
        columns = self.size.width if width is None else width
        self._status_widget.update(
            clip_cells(prefix + self._status_text, max(1, columns - 2)), layout=False,
        )
        if self._bg_since is not None:
            self._refresh_bg_view(columns)

    def _refresh_bg_view(self, width: int | None = None) -> None:
        refresh_bg_strip(
            self._bg_view,
            self._chat,
            width=self.size.width if width is None else width,
            since=self._bg_since,
            tick_seconds=STATUS_TICK_SECONDS,
            frames=SPINNER_FRAMES,
        )

    def _call_from_thread_safe(self, callback: Callable[..., Any], *args: Any) -> None:
        if not self._closed and self._running:
            self.call_from_thread(callback, *args)

    def _update_status_model(self, *, width: int | None = None) -> None:
        views = []
        if self._writer.final_only:
            views.append("final-only")
        if self._writer.tool_detail:
            views.append("tool-detail")
        active_buddies = [
            b.name for b in self._buddies if b.name.casefold() in self._active_buddies
        ]
        if active_buddies:
            views.append("✦ " + " · ✦ ".join(active_buddies))
        thinking = self.current_thinking
        columns = self.size.width if width is None else width
        wt = self._chat.worktree
        workspace, model = status_metadata(
            max(0, columns - 2),
            path=self._workspace_path_label,
            branch=self._branch,
            model=model_name(self.current_entry),
            thinking=intensity_label(thinking),
            views=tuple(views),
            usage=self._chat.usage_snapshot,
            mode=self._chat.mode,
            worktree=wt.name if wt is not None and wt.managed else "",
        )
        self._workspace_widget.update(workspace)
        self._status_model_widget.update(model)

    def _on_worktree_changed(self, event: WorktreeChanged) -> None:
        self._workspace = event.cwd
        self._workspace_path_label = workspace_path_label(event.cwd)
        self._branch = (
            event.worktree.branch
            if event.worktree is not None and event.worktree.branch
            else fast_branch(event.cwd)
        )
        self._check_branch()
        if self._running and self._workspace_widget.is_mounted:
            self._refresh_banner()
            self._update_status_model()

    def _post_exit_worktree_note(self) -> bool:
        wt = self._chat.worktree
        if self._exit_worktree_noted or wt is None or not wt.managed:
            return False
        self._exit_worktree_noted = True
        self._writer.post_line(format_exit_worktree_note(wt), "note")
        return True

    def _session_changed(self) -> None:
        if not self._running or not self._workspace_widget.is_mounted:
            return
        self._preload_model_sdk()
        self._refresh_bg_view()
        self._refresh_queue_view()
        self.fit_page()
        self._update_status()
        self._update_status_model()
        self._plan.sync()

    def _refresh_queue_view(self) -> None:
        view = self._queue_view
        content = format_queue_preview(
            steering=goal_steering_lines(self._chat),
            items=self.pending_items,
            steers=len(self.pending_steers),
            steer_style=self._theme_style("warning"),
            secondary=self._theme_style("secondary"),
        )
        view.update(content or "")
        view.display = content is not None

    def on_text_area_changed(self, event: Any) -> None:
        """Clear the last outcome when the draft changes."""
        if event.text_area is not self._input:
            return
        self._chat.clear_outcome()
        self._update_status()

    # ---- exit gestures ----------------------------------------------------------

    def on_key(self, event: Any) -> None:
        if event.key != "ctrl+c":
            self.cancel_exit_window()

    def _open_exit_window(self, text: str) -> None:
        if self._exit_timer is not None:
            self._exit_timer.stop()
            self._exit_timer = None
        self._exit_window_open = True
        self._exit_prompt_text = text
        self._exit_timer = self.set_timer(_EXIT_WINDOW_SECONDS, self._expire_exit_window)
        self._update_status()

    def cancel_exit_window(self) -> None:
        if not self._exit_window_open:
            return
        self._exit_window_open = False
        self._exit_prompt_text = _EXIT_CONFIRM_TEXT
        if self._exit_timer is not None:
            self._exit_timer.stop()
            self._exit_timer = None
        self._update_status()

    def handle_ctrl_c(self) -> None:
        if self._exit_window_open:
            self.request_exit(immediate=True)
            return
        if self.turn_running or self._chat.has_running_subagents:
            for buddy in self._buddies:
                if buddy.name.casefold() in self._active_buddies:
                    asyncio.create_task(self._chat.runtime.close_buddy(buddy.name))
            goal_pause = self._chat.goal_running
            self._chat.request_stop()
            if goal_pause:
                self._open_exit_window("Goal paused · ctrl+c again to quit")
            else:
                self._open_exit_window("Turn stopped · ctrl+c again to quit")
            return
        if self._side.stop_latest():
            return
        if self.request_paused:
            try:
                self._chat.cancel_model_request()
            except SnowError as err:
                self.paste_notice(err.message)
            return
        self._input.close_menu()
        draft = self._input.draft
        if draft:
            self._input.record_history(draft)
            self._input.set_draft("")
            self._writer.post_line("Draft cleared · ↑ recalls it", "note")
        self._open_exit_window(_EXIT_CONFIRM_TEXT)

    def _expire_exit_window(self) -> None:
        self._exit_window_open = False
        self._exit_prompt_text = _EXIT_CONFIRM_TEXT
        self._exit_timer = None
        self._update_status()

    def _exit_choice(self, choice: str) -> None:
        if choice == "stop":
            self._chat.runtime.stop_session()
        if choice in ("background", "stop"):
            self.request_exit(immediate=True)
        else:
            self._input.focus()

    def request_exit(self, immediate: bool = False) -> None:
        if self._chat.hosted and not immediate and (
            self.turn_running or self._chat.has_running_subagents
            or self._chat.background_running_count or self._chat.goal_running or self._side.active
        ):
            self.push_screen(BackgroundExitScreen(self.cancel_exit_window), self._exit_choice)
            return
        if self._buddy_event_unsubscribe is not None:
            self._buddy_event_unsubscribe()
            self._buddy_event_unsubscribe = None
        self.cancel_exit_window()
        self._screen_reset.stop()
        self._post_exit_worktree_note()
        self._turn_tail.flush()
        self._chat.request_exit(immediate=immediate)

    # ---- commands ---------------------------------------------------------------
    #
    # Commands that only touch the app's own members live below. The ones with
    # a flow of their own are routed to their module: /model to model_flow,
    # /model-buddy to buddy_model_flow, /connect and /decision-model to
    # connect_flow, and /sessions, /resume,
    # /new and /clear to session_commands; /goal, /bg and skills likewise go to
    # goal_commands, background_ui and skill_commands.

    def slash_candidates(self) -> list[dict[str, str]]:
        """The slash menu entries: system commands, then the discovered skills."""
        candidates = skill_candidates(self._chat.list_skills)
        active = [b.name for b in self._buddies if b.name.casefold() in self._active_buddies]
        for item in candidates:
            if item.get("name") == "/buddy":
                item["completion"] = "/buddy "
            elif item.get("name") == "/ask" and len(active) > 1:
                item["completion"] = "/ask "
        return candidates

    def execute_command(self, text: str) -> None:
        name = side_command(text) or text.partition(" ")[0]
        command = next((cmd for cmd in CHAT_COMMANDS if cmd["name"] == name), None)
        if command is not None:
            if images_of(text) and name not in ("/queue", "/steer", "/goal"):
                self.paste_notice(f"{name} does not accept images. Remove the attachment first.")
                return
            getattr(self, command["action"])(prompt_tail(text, len(name)))
            return
        if not run_skill_command(self, text):
            self._writer.post_line(
                f"Unknown command {name!r} · See /help or start"
                " the draft with '\\' to send it as plain text.",
                "error",
            )

    def _command_btw(self, argument: str) -> None:
        self._side.submit("/btw", argument)

    def _command_side(self, argument: str) -> None:
        self._side.submit("/side", argument)

    def _restore_buddies(self) -> None:
        self._buddies = load_buddies()
        configured = {buddy.name.casefold() for buddy in self._buddies}
        self._active_buddies = configured & load_active_buddies(self._workspace)

    def _command_buddy(self, argument: str) -> None:
        self._input.set_draft("")
        name = argument.strip() or DEFAULT_NAME
        buddy = buddy_by_name(self._buddies, name)
        if buddy is None:
            configured = ", ".join(item.name for item in self._buddies) or "none"
            self._writer.post_line(
                f"No configured Buddy named {name!r}. Available: {configured}.", "note"
            )
            return
        key = buddy.name.casefold()
        selected = self._active_buddies ^ {key}
        try:
            save_active_buddies(self._workspace, selected, previous=self._active_buddies)
        except OSError as err:
            self._writer.post_line(f"Cannot save Buddy state: {err}", "error")
            return
        self._active_buddies = selected
        if key not in selected:
            asyncio.create_task(self._chat.runtime.close_buddy(buddy.name))
            self._writer.post_line(f"✦ {buddy.name} disabled", "note")
        else:
            model = buddy.model or self.current_entry.id
            entry = next((item for item in self._entries if item.id == buddy.model), None)
            level = buddy_thinking(entry, buddy.thinking) if entry is not None else None
            if level is not None:
                model = f"{model} (thinking: {intensity_label(level)})"
            follow = ""
            if buddy.on_main_reply:
                try:
                    decision = load_decision_model()
                except SnowError:
                    follow = " · /ask only · check /decision-model settings"
                else:
                    follow = (
                        f" · auto via {decision.id} (Buddy model on quota limits)"
                        if decision else " · auto via Buddy model"
                    )
            scope = "read-only"
            if {"Bash", "Write", "Edit"}.intersection(buddy.tools):
                scope = "write access"
                if self._chat.mode == PLAN:
                    scope = "read-only in Plan · write access in Auto"
            self._writer.post_line(
                f"✦ {buddy.name} enabled ({model} · {scope}{follow})"
                f" · /buddy {buddy.name} to disable", "note"
            )
        self._session_changed()

    def _command_ask(self, argument: str) -> None:
        self._input.set_draft("")
        active = [item for item in self._buddies if item.name.casefold() in self._active_buddies]
        if not active:
            self._writer.post_line("No active Buddy. Use /buddy to enable the mentor.", "note")
            return
        pieces = argument.strip().split(maxsplit=1)
        buddy = buddy_by_name(tuple(active), pieces[0]) if pieces else None
        if buddy is not None:
            question = pieces[1] if len(pieces) > 1 else ""
        elif len(active) == 1:
            buddy = active[0]
            question = argument.strip()
        else:
            names = ", ".join(b.name for b in active)
            self._writer.post_line(f"Usage: /ask <name> <question> · Active: {names}", "note")
            return
        if not question:
            self._writer.post_line(f"Usage: /ask {buddy.name} <question>", "note")
            return
        self._side.submit("/ask " + buddy.name, question, buddy=buddy)

    def _on_buddy_runtime_event(self, event: Any) -> None:
        if isinstance(event, SessionSwitched):
            if self._chat.hosted:
                self._writer.finish_turn()
                self._turn_tail.flush()
                self._turn_tail.end_capture()
                self._active_since = self._bg_since = None
                self._config_path = self._chat.runtime.config_path
                self._entries = self._chat.runtime.entries
                self._default_model_id = self._chat.runtime.default_model_id
                self._side.detach()
            workspace = Path(event.info.cwd).expanduser().resolve()
            if workspace != self._workspace.expanduser().resolve():
                # another workspace has its own input history
                self._input.load_history(load_input_history(workspace))
                self._workspace_path_label = workspace_path_label(workspace)
                self._branch = fast_branch(workspace)
            self._workspace = workspace
            self._restore_buddies()
            self._session_changed()
            return
        if self._chat.hosted or not isinstance(event, TurnCommitted) or not event.reply.strip():
            return
        for buddy in self._buddies:
            if buddy.on_main_reply and buddy.name.casefold() in self._active_buddies:
                self._chat.runtime.follow_buddy(buddy, event, self._side.follow)

    def _command_exit(self, _argument: str) -> None:
        self._input.set_draft("")
        self.request_exit()

    def _command_goal(self, argument: str) -> None:
        self._input.set_draft("")
        run_goal_command(self, argument)

    def _command_bg(self, argument: str) -> None:
        self._input.set_draft("")
        run_bg_command(self, argument)

    def _command_task(self, argument: str) -> None:
        submit_task(self, argument)

    def _command_task_list(self, argument: str) -> None:
        browse_tasks(self, "queue", argument)

    def _command_task_show(self, argument: str) -> None:
        browse_tasks(self, "show", argument)

    def _command_task_history(self, argument: str) -> None:
        browse_tasks(self, "history", argument)

    def _command_help(self, _argument: str) -> None:
        self._input.set_draft("")
        self.open_key_help()

    def _command_model(self, argument: str) -> None:
        self._model_flow.run(argument)

    def _command_model_buddy(self, argument: str) -> None:
        self._buddy_model_flow.run(argument)

    def _command_connect(self, _argument: str) -> None:
        self._connect_flow.run(_argument)

    def _command_decision_model(self, _argument: str) -> None:
        self._connect_flow.run_decision(_argument)

    def _command_project(self, argument: str) -> None:
        self._project_command.run(argument)

    def _command_worktree(self, argument: str) -> None:
        handle_worktree_command(self, argument)

    def _command_sessions(self, argument: str) -> None:
        self._session_commands.resume(argument)

    def _command_retry(self, argument: str) -> None:
        self._input.set_draft("")
        try:
            if argument == "cancel":
                self._chat.cancel_model_request()
            elif not argument:
                self._chat.retry_model_request()
            else:
                raise SnowError("invalid_arguments", "Use /retry or /retry cancel.")
        except SnowError as err:
            self._writer.post_line(err.message, "error")

    def _command_resume(self, argument: str) -> None:
        self._session_commands.resume(argument)

    def _command_fork(self, argument: str) -> None:
        self._session_commands.fork(argument)

    def _command_compact(self, argument: str) -> None:
        self._session_commands.compact(argument)

    def _command_usage(self, _argument: str) -> None:
        """Read-only usage / context detail, viewable while a turn runs."""
        self._input.set_draft("")
        snapshot = getattr(self._chat, "usage_snapshot", None)
        if snapshot is None:
            self._writer.post_result("Token usage", [muted("Usage tracking is unavailable.")])
            return
        entry = self.current_entry
        _window, window_source = resolve_context_window(entry)
        detail = format_usage_detail(
            model_id=entry.id,
            provider=entry.display_provider,
            protocol=entry.protocol,
            snapshot=snapshot,
            window_source=window_source,
        )
        self._writer.post_result("Token usage", detail)

    def _command_view(self, _argument: str) -> None:
        self._input.set_draft("")
        self.toggle_final_only()

    def _command_steer(self, argument: str) -> None:
        """/steer [TEXT]: steer now; without TEXT promote the oldest queued."""
        self._input.set_draft("")
        if argument:
            self.submit_steer(argument)
            return
        if not self.promote_queued():
            self._writer.post_line(
                "/steer: give the correction text, or queue one first"
                " (ctrl+n / /queue TEXT) to promote it.",
                "note",
            )

    def _command_queue(self, argument: str) -> None:
        """/queue [TEXT]: queue a follow-up; without TEXT list pending items."""
        self._input.set_draft("")
        if argument:
            self.submit_queue(argument)
            return
        steers, queues = self.pending_steers, self.pending_queues
        if not steers and not queues:
            self._writer.post_line("inbox is empty.", "note")
            return
        counts = " · ".join(
            [f"{len(steers)} steer" if steers else "", f"{len(queues)} queued" if queues else ""]
        )
        self._writer.post_line(f"pending: {counts}.", "note")

    def _command_clear(self, _argument: str) -> None:
        if self._session_commands.switch_blocked("clear"):
            return
        self._input.set_draft("")
        self._session_commands.start_fresh()

    def _command_new(self, _argument: str) -> None:
        """/new: fresh unsaved session on a cleared screen; a saved one stays on disk."""
        if self._session_commands.switch_blocked("switch sessions"):
            return
        self._input.set_draft("")
        self._session_commands.start_fresh()

    # ---- submissions and modals ---------------------------------------------------

    def _resume_on_submit(self) -> bool:
        return self.turn_running or not (self._chat.inbox_paused or self._chat.request_paused)

    def paste_notice(self, message: str) -> None:
        self._writer.post_line(message, "note")

    def submit_message(self, text: str) -> None:
        try:
            self._chat.submit(text)
        except SnowError as err:
            self._input.set_draft(text)
            self.paste_notice(err.message)

    def submit_steer(self, text: str) -> None:
        """Steer the running turn, or resume a paused model request with it."""
        try:
            self._chat.submit_steer(
                text, resume_if_paused=self._resume_on_submit() or self._chat.request_paused
            )
        except SnowError as err:
            self._input.set_draft(text)
            self.paste_notice(err.message)

    def submit_queue(self, text: str) -> None:
        """Queue the draft behind the current turn; a paused inbox stays paused."""
        try:
            self._chat.submit_queue(text, resume_if_paused=self._resume_on_submit())
        except SnowError as err:
            self._input.set_draft(text)
            self.paste_notice(err.message)

    def promote_queued(self) -> bool:
        """ctrl+p: promote the oldest queued item to steer; never the draft."""
        return self._chat.promote_queued() is not None

    def recall_queued(self) -> str | None:
        return self._chat.recall_queued()

    def record_input_history(self, text: str) -> None:
        append_input_history(self._workspace, text)

    def resume_queue(self) -> None:
        if (self.turn_running or self._chat.request_paused) and not self._chat.goal_running:
            self._chat.promote_queued(latest=True)
            return
        self._chat.clear_outcome()
        self._chat.resume()

    def open_history_search(self) -> None:
        self.push_screen(
            HistorySearchScreen(self._input.draft_history, self.cancel_exit_window),
            self._history_picked,
        )

    def _history_picked(self, text: str | None) -> None:
        if text is not None:
            self._input.set_draft(text)
            self._input.reset_recall()
        self._input.focus()

    def open_key_help(self) -> None:
        self.push_screen(
            HelpScreen(self._session_info(), self.cancel_exit_window),
            lambda _r: self._input.focus(),
        )

    # ---- view toggles -----------------------------------------------------------

    def toggle_final_only(self) -> None:
        """ctrl+t / /view: later turns print only answers, errors and files."""
        self._writer.final_only = not self._writer.final_only
        self._update_status_model()

    def toggle_tool_detail(self) -> None:
        """ctrl+o: toggle expanded thinking & tool details across the entire session."""
        if len(self.screen_stack) > 1:
            return
        self._writer.tool_detail = not self._writer.tool_detail
        self._side.refresh(detail_changed=True)
        if self._turn_tail.has_expandable_history():
            self._redraw_session_for_detail()
        else:
            self._update_status_model()

    def _redraw_session_for_detail(self) -> None:
        """Clear screen + scrollback and redraw the whole session in the new detail mode."""
        driver = self._driver
        live = driver is not None and not self.is_headless and not self._closed and self._running
        with self.batch_update():
            self._update_status_model()
            prefix = self._turn_tail.redraw_for_detail()
            if live:
                self._resize_coordinator.prepare_session_redraw(prefix)
            else:
                self._transcript_chunks = [prefix] if prefix else []
        if (
            live
            and self._resize_coordinator.has_pending_redraw
            and self._resize_coordinator.settled_generation() is not None
        ):
            self.screen._compositor_refresh()

    def toggle_mode(self) -> None:
        """shift+tab: Auto <-> Plan on the idle boundary (see PlanModeHost)."""
        self._plan.toggle()

    async def action_chat_ctrl_c(self) -> None:
        if isinstance(self.screen, BackgroundExitScreen):
            self.screen.action_stop_and_exit()
            return
        if len(self.screen_stack) > 1:
            self.cancel_exit_window()
            # Use the same binding chain as Esc, including any focused
            # control within the modal. Resolve it before the next key.
            if not await self._check_bindings("escape", priority=True):
                await self._check_bindings("escape")
            return
        self.handle_ctrl_c()

    def action_toggle_tool_detail(self) -> None:
        self.toggle_tool_detail()

    def action_toggle_view(self) -> None:
        self.toggle_final_only()
