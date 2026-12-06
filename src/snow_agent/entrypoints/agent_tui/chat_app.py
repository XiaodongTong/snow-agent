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
from textual.app import WINDOWS, App, ComposeResult
from textual.binding import Binding
from textual.color import Color, ColorParseError
from textual.containers import Horizontal
from textual.widgets import Static

from ...core.agent_sessions import OpenedSession
from ...core.agent_usage import resolve_context_window
from ...core.errors import SnowError
from .background_ui import post_orphaned_bg_note, refresh_bg_strip, run_bg_command
from .command_output import format_queue_preview, format_skills_listing, format_usage_detail
from .commands import CHAT_COMMANDS
from .exit_keys import _EXIT_CONFIRM_TEXT, _EXIT_WINDOW_SECONDS
from .goal_commands import goal_info_line, goal_steering_lines, run_goal_command
from .inline_resize import InlineResizeCoordinator, sync_app_cursor
from .input import ChatInput
from .palette import (
    SNOW_INLINE_THEME_NAME,
    build_textual_inline_theme,
    default_transcript_palette,
)
from .pickers import (
    _THINKING_CANCEL,
    HelpScreen,
    HistorySearchScreen,
    ModelPickerScreen,
    ThinkingPickerScreen,
    thinking_preselect,
)
from .presentation import intensity_label, model_label, model_name, muted
from .provider_setup import (
    _default_catalog_loader,
    _default_model_lister,
    _default_provider_saver,
)
from .screen_reset import ScreenReset
from .search_setup import (
    SearchKeyScreen,
    _default_search_adder,
    _default_search_default_setter,
    _default_search_lister,
    _default_search_remover,
    format_search_listing,
    parse_search_command,
)
from .session import ChatSession
from .session_picker import (
    SESSIONS_LISTING_LIMIT,
    SessionPickerScreen,
    format_sessions_listing,
)
from .setup_hosts import ProviderSetupScreen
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
from .terminal import EofAwareLinuxInlineDriver
from .tool_detail import clip_cells
from .transcript import TranscriptWriter
from .turn_tail import TurnTail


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
        if headless or not inline or WINDOWS:
            return super()._build_driver(headless, inline, mouse, size)
        from textual import constants

        return EofAwareLinuxInlineDriver(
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
        entries: Any,
        entry: Any,
        tools: Any,
        workspace: Path,
        session_factory: Any,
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
        search_lister: Callable[[], dict[str, Any]] = _default_search_lister,
        search_adder: Callable[[str, str], dict[str, Any]] = _default_search_adder,
        search_default_setter: Callable[[str], dict[str, Any]] = _default_search_default_setter,
        search_remover: Callable[[str], dict[str, Any]] = _default_search_remover,
    ) -> None:
        super().__init__()
        self.register_theme(build_textual_inline_theme())
        self.theme = SNOW_INLINE_THEME_NAME
        self._entries = tuple(entries)
        self._tools = tools
        resolved_root = getattr(tools, "root", None)
        self._workspace = (
            resolved_root if isinstance(resolved_root, Path) else Path(workspace).resolve()
        )
        self._workspace_path_label = workspace_path_label(self._workspace)
        self._branch = fast_branch(self._workspace)
        self._config_path = Path(config_path) if config_path is not None else _default_models_path()
        self._persistence = persistence
        self._initial_turns = tuple(initial_turns)
        self._total_turns = int(total_turns)
        self._startup_notes = tuple(startup_notes)
        self._default_model_id = default_model_id
        self._catalog_loader = catalog_loader
        self._model_lister = model_lister
        self._provider_saver = provider_saver
        self._search_lister = search_lister
        self._search_adder = search_adder
        self._search_default_setter = search_default_setter
        self._search_remover = search_remover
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
        self._bg_view = Static("", id="bg-view", markup=False)
        self._queue_view = Static("", id="queue-view", markup=False)
        self._command_menu = Static("", id="command-menu", markup=False)
        self._input = ChatInput(self, self._command_menu, id="input")
        self._composer = Horizontal(
            Static("❯", id="input-prompt", markup=False), self._input, id="composer"
        )
        self._transcript_chunks: list[str] = []
        self._turn_tail = TurnTail(
            self.write_transcript_or_sink, self._page_budget, self._theme_style,
            self._sync_cursor,
        )
        self._writer = TranscriptWriter(
            self._turn_tail.emit,
            width=max(1, self.size.width),
            palette=self._transcript_palette(),
        )
        self._turn_tail.attach(self._writer)
        self._writer.on_thinking = self._turn_tail.handle_thinking
        self._writer.on_tool_event = self._turn_tail.handle_tool_event
        self._chat = ChatSession(
            entry,
            tools,
            thinking,
            session_factory,
            presentation=self._writer,
            start_worker=lambda work: self.run_worker(work, group="turn", exit_on_error=False),
            defer=self.call_after_refresh,
            changed=self._session_changed,
            exit_chat=self.exit,
            persistence=persistence,
            initial_history=tuple(initial_history),
            reviewer_session_factory=reviewer_factory,
            call_from_thread=self._call_from_thread_safe,
        )
        self._exit_window_open = False
        self._exit_prompt_text = _EXIT_CONFIRM_TEXT
        self._exit_timer: Any = None
        self._screen_reset = ScreenReset(self)
        self._resize_coordinator = InlineResizeCoordinator(self)

    # ---- session and state properties ---------------------------------------

    @property
    def turn_running(self) -> bool:
        """Whether a turn is currently running."""
        return self._chat.turn_running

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
    def session(self) -> Any:
        """The active conversation session."""
        return self._chat.session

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
        if self.current_thinking is not None:
            info.append(("Thinking", self.current_thinking.label.removeprefix("thinking: ")))
        persistence = self._persistence
        if persistence is not None:
            state = f"{persistence.turn_count} turns" if persistence.persisted else "Unsaved"
            info.append(("Session ID", f"{persistence.session_id} · {state}"))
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
        yield self._bg_view
        yield self._queue_view
        yield self._command_menu
        yield self._composer
        yield self._status_widget
        with Horizontal(id="context-row"):
            yield self._workspace_widget
            yield self._status_model_widget

    def on_mount(self) -> None:
        self._writer.width = max(1, self.size.width)
        self._input.focus()
        self._update_status()
        self._update_status_model()
        self._check_branch()
        self.set_interval(2, self._check_branch)
        self._print_banner()
        if self._initial_turns:
            self._writer.replay_session(
                self._current_session_id() or "",
                self._initial_turns,
                total_turns=self._total_turns,
                model_id=self.current_entry.id,
            )
        for note in self._startup_notes:
            self._writer.post_line(note, "note")
        post_orphaned_bg_note(self.session, self._writer)
        self._writer.visual_thinking = not self.is_headless

    def _print_banner(self, notes: Any = ()) -> None:
        """The banner and its notes as final rows: never held as page blocks."""
        from ... import __version__

        self._writer.reset_screen()
        holding = self._writer.visual_thinking
        self._writer.visual_thinking = False
        try:
            self._writer.banner(
                f"snow-agent {__version__}",
                self.header_text(),
                workspace=self._workspace_path_label,
                branch=self._branch,
            )
            for note in notes:
                self._writer.post_line(note, "note")
        finally:
            self._writer.visual_thinking = holding

    async def on_unmount(self) -> None:
        if self._activity_timer is not None:
            self._activity_timer.stop()
        self._screen_reset.stop()
        self._resize_coordinator.stop()
        await self._chat.shutdown()

    def _begin_terminal_resize(self) -> None:
        self._resize_coordinator.begin_pending()

    def _commit_terminal_resize(self, driver: Any) -> None:
        self._resize_coordinator.schedule_commit(driver)

    def _display(self, screen: Any, renderable: Any) -> None:
        self._resize_coordinator.display(screen, renderable, super()._display)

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
    # Inline mechanics: back to the region's top-left, print the chunk with
    # each row clearing its line, then repaint the region at once. No erase to
    # the screen end: a full page turns it into a full clear, which tmux keeps
    # in its scrollback. UI thread only.

    def write_transcript_or_sink(self, chunk: str) -> None:
        """TranscriptWriter emit sink: print live inline, buffer headless only.

        The terminal's scrollback owns the history, so the chunk buffer (the
        ``transcript_text`` test sink) only fills when there is no live driver
        to print to, i.e. in headless pilot runs.
        """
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
            self._active_since = monotonic()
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
        thinking = self.current_thinking
        columns = self.size.width if width is None else width
        workspace, model = status_metadata(
            max(0, columns - 2),
            path=self._workspace_path_label,
            branch=self._branch,
            model=model_name(self.current_entry),
            thinking=intensity_label(thinking),
            views=tuple(views),
            usage=self._chat.usage_snapshot,
        )
        self._workspace_widget.update(workspace)
        self._status_model_widget.update(model)

    def _session_changed(self) -> None:
        self._refresh_bg_view()
        self._refresh_queue_view()
        self.fit_page()
        self._update_status()
        self._update_status_model()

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

    def _sync_modal_exit_hint(self, text: str | None) -> None:
        if len(self.screen_stack) <= 1:
            return
        setter = getattr(self.screen, "set_exit_hint", None)
        if callable(setter):
            setter(text)

    def _open_exit_window(self, text: str) -> None:
        if self._exit_timer is not None:
            self._exit_timer.stop()
            self._exit_timer = None
        self._exit_window_open = True
        self._exit_prompt_text = text
        self._exit_timer = self.set_timer(_EXIT_WINDOW_SECONDS, self._expire_exit_window)
        self._sync_modal_exit_hint(text)
        self._update_status()

    def cancel_exit_window(self) -> None:
        if not self._exit_window_open:
            return
        self._exit_window_open = False
        self._exit_prompt_text = _EXIT_CONFIRM_TEXT
        if self._exit_timer is not None:
            self._exit_timer.stop()
            self._exit_timer = None
        self._sync_modal_exit_hint(None)
        self._update_status()

    def handle_ctrl_c(self) -> None:
        if self._exit_window_open:
            self.request_exit(immediate=True)
            return
        if len(self.screen_stack) > 1:
            if self._chat.has_running_subagents:
                self._chat.request_stop()
            if isinstance(self.screen, ProviderSetupScreen):
                # The /connect wizard owns its quit flow: first press
                # prompts, second press dismisses back to the chat with
                # nothing saved.
                self.screen.handle_setup_ctrl_c()
                return
            self._open_exit_window(_EXIT_CONFIRM_TEXT)
            return
        if self.turn_running or self._chat.has_running_subagents:
            goal_pause = self._chat.goal_running
            self._chat.request_stop()
            if goal_pause:
                self._open_exit_window("Goal paused · ctrl+c again to quit")
            else:
                self._open_exit_window("Turn stopped · ctrl+c again to quit")
            return
        self._input.close_menu()
        draft = self._input.text
        if draft:
            self._input.record_history(draft)
            self._input.set_draft("")
            self._writer.post_line("Draft cleared · ↑ recalls it", "note")
        self._open_exit_window(_EXIT_CONFIRM_TEXT)

    def _expire_exit_window(self) -> None:
        self._exit_window_open = False
        self._exit_prompt_text = _EXIT_CONFIRM_TEXT
        self._exit_timer = None
        self._sync_modal_exit_hint(None)
        self._update_status()

    def request_exit(self, immediate: bool = False) -> None:
        self.cancel_exit_window()
        self._turn_tail.flush()
        self._chat.request_exit(immediate=immediate)

    # ---- commands ---------------------------------------------------------------

    def execute_command(self, text: str) -> None:
        name, _, argument = text.partition(" ")
        command = next((cmd for cmd in CHAT_COMMANDS if cmd["name"] == name), None)
        if command is None:
            self._writer.post_line(
                f"Unknown command {name!r} · See /help or start"
                " the draft with '\\' to send it as plain text.",
                "error",
            )
            return
        getattr(self, command["action"])(argument.strip())

    def _command_exit(self, _argument: str) -> None:
        self._input.set_draft("")
        self.request_exit()

    def _command_goal(self, argument: str) -> None:
        self._input.set_draft("")
        run_goal_command(self, argument)

    def _command_bg(self, argument: str) -> None:
        self._input.set_draft("")
        run_bg_command(self, argument)

    def _command_help(self, _argument: str) -> None:
        self._input.set_draft("")
        self.open_key_help()

    def _command_model(self, argument: str) -> None:
        if self.turn_running:
            self._writer.post_line(
                "Finish or cancel the current turn before switching models.", "note"
            )
            return
        self._input.set_draft("")
        self._open_model_flow(argument or None)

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

    def _command_connect(self, _argument: str) -> None:
        if self.turn_running:
            self._writer.post_line(
                "Finish or cancel the current turn before adding a provider.", "note"
            )
            return
        self._input.set_draft("")
        self._open_connect_flow()

    def _command_skills(self, argument: str) -> None:
        self._input.set_draft("")
        lister = getattr(self._tools, "list_skills", None)
        if not callable(lister):
            self._writer.post_result("Skills", [muted("Skills are unavailable in this session.")])
            return
        catalog = lister()
        if argument:
            entry = catalog.find(argument)
            if entry is None:
                available = ", ".join(item.name for item in catalog.entries) or "(none)"
                self._writer.post_line(
                    f"/skills: no skill named {argument!r}; available: {available}.",
                    "error",
                )
                return
            self._writer.post_line(f"skill {entry.name} [{entry.source}] triggered.", "note")
            # A skill run must not hijack an unrelated running turn: always
            # queue it and let the idle boundary start it.
            self._chat.submit(
                f"Load the skill '{entry.name}' and follow its instructions.",
                delivery="queue",
            )
            return
        self._writer.post_result("Skills", format_skills_listing(catalog))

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
        if self._session_switch_blocked("clear"):
            return
        self._input.set_draft("")
        self._start_fresh_session()

    def _command_new(self, _argument: str) -> None:
        """/new: fresh unsaved session on a cleared screen; a saved one stays on disk."""
        if self._session_switch_blocked("switch sessions"):
            return
        self._input.set_draft("")
        self._start_fresh_session()

    def _session_switch_blocked(self, action: str) -> bool:
        if self.turn_running or self._chat.has_pending_inbox:
            self._writer.post_line(
                f"Stop the turn (ctrl+c) and recall pending messages (↑)"
                f" before you {action}.",
                "note",
            )
            return True
        return False

    def _start_fresh_session(self) -> None:
        """/new and /clear: the conversation leaves the screen like a new chat."""
        if self._chat.after_subagent_shutdown(self._start_fresh_session):
            return
        previous = None
        persistence = self._persistence
        if persistence is not None and persistence.persisted:
            previous = f"previous session {persistence.session_id} kept on disk."
        self._chat.start_new_session()
        self._input.reset_recall()
        self._screen_reset.start(previous)
        self._update_status_model()

    # ---- saved sessions: listing and resume --------------------------------------

    def _command_sessions(self, argument: str) -> None:
        """/sessions [all]: the workspace's (or every workspace's) recent sessions."""
        self._input.set_draft("")
        from ...core.agent_sessions import agent_sessions_list

        show_all = argument.strip().lower() == "all"
        try:
            result = agent_sessions_list(
                cwd=None if show_all else str(self._workspace),
                limit=SESSIONS_LISTING_LIMIT,
            )
        except SnowError as err:
            self._writer.post_line(self._session_error_text(err, "/sessions"), "error")
            return
        sessions = result["sessions"]
        self._writer.post_result(
            f"Saved sessions · {len(sessions)}",
            format_sessions_listing(
                sessions, self._current_session_id(), show_cwd=show_all,
                width=max(1, self._writer.width - 2),
            ),
        )

    def _command_resume(self, argument: str) -> None:
        """/resume [ID]: switch to a saved session (inline picker without ID)."""
        if self._session_switch_blocked("switch sessions"):
            return
        self._input.set_draft("")
        if argument.strip():
            self._resume_session(argument.strip())
            return
        from ...core.agent_sessions import agent_sessions_list

        try:
            result = agent_sessions_list(cwd=str(self._workspace), limit=SESSIONS_LISTING_LIMIT)
        except SnowError as err:
            self._writer.post_line(self._session_error_text(err, "/resume"), "error")
            return
        sessions = result["sessions"]
        if not sessions:
            self._writer.post_line(
                "No saved agent sessions in this workspace yet.", "note"
            )
            return
        self.push_screen(
            SessionPickerScreen(sessions, self._current_session_id(), self.cancel_exit_window),
            self._session_picked,
        )

    def _session_picked(self, session_id: str | None) -> None:
        self._input.focus()
        if session_id:
            self._resume_session(session_id)

    def _resume_session(self, session_id: str) -> None:
        persistence = self._persistence
        if persistence is None:
            self._writer.post_line("saved sessions are not available here.", "note")
            return
        try:
            opened = persistence.resume_in_place(
                session_id,
                config=self._models_config(),
                current_workspace=self._workspace,
            )
        except SnowError as err:
            self._writer.post_line(self._session_error_text(err, "/resume"), "error")
            return
        if not self._chat.after_subagent_shutdown(lambda: self._replay_session(opened)):
            self._replay_session(opened)

    def _replay_session(self, opened: OpenedSession) -> None:
        self._chat.load_resumed_session(opened.entry, opened.thinking, opened.messages)
        self._input.reset_recall()
        self._writer.replay_session(
            opened.session_id,
            opened.turns,
            total_turns=opened.total_turns,
            model_id=opened.entry.id,
        )
        for note in opened.notes:
            self._writer.post_line(note, "note")
        post_orphaned_bg_note(self.session, self._writer)
        self._update_status_model()

    def _models_config(self) -> Any:
        from ...core.agent_models import ModelsConfig

        return ModelsConfig(
            entries=self._entries,
            default_id=self._default_model_id,
            config_path=self._config_path,
        )

    def _current_session_id(self) -> str | None:
        persistence = self._persistence
        return persistence.session_id if persistence is not None else None

    def _session_error_text(self, err: SnowError, command: str = "/sessions") -> str:
        steps = " ".join(err.next_steps or ())
        text = f"{command}: error[{err.code}]: {err.message}"
        return f"{text}\n  next: {steps}" if steps else text

    # ---- submissions and modals ---------------------------------------------------

    def _resume_on_submit(self) -> bool:
        """Whether a queued/steered draft may clear a paused idle inbox."""
        return not (self._chat.inbox_paused and not self._chat.turn_running)

    def submit_message(self, text: str) -> None:
        self._chat.submit(text)

    def submit_steer(self, text: str) -> None:
        """Steer the running turn (or start the next turn when idle)."""
        self._chat.submit_steer(text, resume_if_paused=self._resume_on_submit())

    def submit_queue(self, text: str) -> None:
        """Queue the draft behind the current turn; a paused inbox stays paused."""
        self._chat.submit_queue(text, resume_if_paused=self._resume_on_submit())

    def promote_queued(self) -> bool:
        """ctrl+p: promote the oldest queued item to steer; never the draft."""
        return self._chat.promote_queued() is not None

    def recall_queued(self) -> str | None:
        return self._chat.recall_queued()

    def resume_queue(self) -> None:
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

    def _open_model_flow(self, argument: str | None) -> None:
        """/model [ID]: searchable picker, or direct switch by id."""
        if argument:
            entry = next((item for item in self._entries if item.id == argument), None)
            if entry is None:
                self._writer.post_line(
                    f"/model: no model id {argument!r}; run /model without"
                    " arguments to pick from the list.",
                    "error",
                )
                return
            self._push_thinking_flow(entry)
            return
        self.push_screen(
            ModelPickerScreen(
                self._model_groups(),
                self.current_entry.id,
                self.current_thinking,
                self.cancel_exit_window,
            ),
            self._model_flow_result,
        )

    def _model_flow_result(self, result: Any) -> None:
        if result is None:
            self._input.focus()
            return
        entry, thinking = result
        self._switch_entry(entry, thinking)
        self._input.focus()

    def _push_thinking_flow(self, entry: Any) -> None:
        """Open the thinking picker for ``entry`` and apply on confirm."""
        from ...core.agent_models import thinking_choices

        choices = thinking_choices(entry)
        if not choices:
            self._switch_entry(entry, None)
            self._input.focus()
            return
        self.push_screen(
            ThinkingPickerScreen(
                entry.id,
                choices,
                thinking_preselect(entry, choices, self.current_thinking),
                self.cancel_exit_window,
            ),
            self._thinking_flow_result(entry),
        )

    def _thinking_flow_result(self, entry: Any) -> Callable[[Any], None]:
        def _apply(choice: Any) -> None:
            if choice is _THINKING_CANCEL:
                return  # cancelled: nothing changes
            self._switch_entry(entry, choice)
            self._input.focus()

        return _apply

    def _model_groups(self) -> list[tuple[str, tuple[Any, ...]]]:
        from ...core.agent_models import group_by_provider

        return group_by_provider(self._entries)

    # ---- /connect: add a provider inside the chat ----------------------------

    def _open_connect_flow(self) -> None:
        """/connect: the guided provider wizard as a bounded inline modal.

        The wizard shares the first-run flow (same catalog, discovery and
        merge semantics) and targets the models.yaml this session actually
        loaded, so ``--config`` and the config-dir environment variable are
        honoured.
        """
        self.push_screen(
            ProviderSetupScreen(
                config_path=self._config_path,
                catalog_loader=self._catalog_loader,
                model_lister=self._model_lister,
                saver=self._provider_saver,
            ),
            self._connect_flow_result,
        )

    def _connect_flow_result(self, result: Any) -> None:
        self._input.focus()
        if not isinstance(result, Path):
            return  # cancelled or backed out: session and config untouched
        self._absorb_saved_config(result)

    def _absorb_saved_config(self, path: Path) -> None:
        """Refresh the session after /connect saved a provider.

        Reloads the saved document (re-validated by the normal parser) and
        replaces the picker's entry list. The active session keeps the
        current model and conversation until the user switches via /model.
        """
        from ...core.agent_models import load_models_config

        try:
            config = load_models_config(path)
        except SnowError as err:
            self._writer.post_line(
                f"/connect: saved {path.name} but it failed to reload"
                f" ({err.code}); restart snow-agent to pick it up.",
                "error",
            )
            return
        before = {entry.id for entry in self._entries}
        self._entries = tuple(config.entries)
        added = [entry.id for entry in config.entries if entry.id not in before]
        if added:
            listed = ", ".join(added[:4]) + ("…" if len(added) > 4 else "")
            note = (
                f"Saved {listed} to {path.name} · Use /model to switch"
            )
        else:
            note = (
                f"Updated {path.name} ({len(config.entries)} models) · Use /model to switch"
            )
        self._writer.post_line(note, "note")

    # ---- /search: the WebSearch providers --------------------------------------

    def _command_search(self, argument: str) -> None:
        """/search [add|default|remove ID]: list, add, choose and remove search providers."""
        if self.turn_running:
            self._writer.post_line(
                "Finish or cancel the current turn before changing search providers.",
                "note",
            )
            return
        self._input.set_draft("")
        operation, provider_id = parse_search_command(argument)
        if operation == "list":
            self._search_list()
        elif operation == "unknown":
            unknown = argument.split()[0]
            self._writer.post_line(
                f"/search: unknown operation {unknown!r}; use /search,"
                " /search add ID, /search default ID or /search remove ID.",
                "error",
            )
        elif provider_id is None:
            self._writer.post_line(
                f"/search {operation}: name a provider id; /search lists them.", "error"
            )
        elif operation == "add":
            self._search_add(provider_id)
        elif operation == "default":
            self._search_set_default(provider_id)
        else:
            self._search_remove(provider_id)

    def _search_list(self) -> None:
        try:
            result = self._search_lister()
        except SnowError as err:
            self._writer.post_line(self._search_error_text(err), "error")
            return
        self._writer.post_result("Search providers", format_search_listing(result))

    def _search_add(self, provider_id: str) -> None:
        """/search add ID: read the key in the masked modal, then save it off the UI thread."""
        from ...core.search_providers import SEARCH_PROVIDERS

        provider = SEARCH_PROVIDERS.get(provider_id)
        if provider is None:
            self._writer.post_line(
                f"/search add: no search provider {provider_id!r}; supported:"
                f" {', '.join(SEARCH_PROVIDERS)}.",
                "error",
            )
            return
        self.push_screen(
            SearchKeyScreen(
                provider_id=provider.id,
                provider_name=provider.name,
                key_url=provider.key_url,
                cancel_exit_window=self.cancel_exit_window,
            ),
            self._search_key_entered(provider.id),
        )

    def _search_key_entered(self, provider_id: str) -> Callable[[str | None], None]:
        """The modal callback: save a typed key; nothing happens on cancel."""
        def _save(key: str | None) -> None:
            self._input.focus()
            if not key:
                return

            def job() -> None:
                try:
                    result = self._search_adder(provider_id, key)
                except SnowError as err:
                    self.call_from_thread(self._search_failed, err)
                except Exception:  # noqa: BLE001 - the chat must survive a failed save
                    self.call_from_thread(
                        self._search_failed,
                        SnowError(
                            "search_config_invalid",
                            "Saving the search provider failed unexpectedly.",
                            next_steps=("Retry, or run 'snow-agent agent search add'.",),
                        ),
                    )
                else:
                    self.call_from_thread(self._search_saved, result)

            self.run_worker(job, thread=True, exclusive=True, group="search-save")

        return _save

    def _search_saved(self, result: dict[str, Any]) -> None:
        """A credential was saved: note that WebSearch uses it from now on."""
        provider = result["provider"]
        default_note = (
            "; it is the default" if result.get("default_provider") == provider["id"] else ""
        )
        self._writer.post_line(
            f"Saved the {provider['name']} search credential{default_note};"
            " WebSearch uses it from now on.",
            "note",
        )

    def _search_failed(self, err: SnowError) -> None:
        self._writer.post_line(self._search_error_text(err, "/search add"), "error")

    def _search_set_default(self, provider_id: str) -> None:
        try:
            result = self._search_default_setter(provider_id)
        except SnowError as err:
            self._writer.post_line(self._search_error_text(err, "/search default"), "error")
            return
        self._writer.post_line(
            f"Default search provider: {result['default_provider']}.", "note"
        )

    def _search_remove(self, provider_id: str) -> None:
        try:
            result = self._search_remover(provider_id)
        except SnowError as err:
            self._writer.post_line(self._search_error_text(err, "/search remove"), "error")
            return
        default = result.get("default_provider")
        tail = (
            f"; the default is now {default}"
            if default
            else "; no search provider is configured"
        )
        self._writer.post_line(f"Removed search provider {result['removed']!r}{tail}.", "note")

    def _search_error_text(self, err: SnowError, command: str = "/search") -> str:
        steps = " ".join(err.next_steps or ())
        text = f"{command}: error[{err.code}]: {err.message}"
        return f"{text}\n  next: {steps}" if steps else text

    def _switch_entry(self, entry: Any, thinking: Any) -> None:
        """Apply a confirmed model selection to the current conversation."""
        try:
            if not self._chat.switch_model(entry, thinking):
                return
        except SnowError as err:
            self._writer.post_line(
                f"Switch to {entry.id} failed ({err.code}); keeping {self.current_entry.id}.",
                "error",
            )
            return
        except Exception:  # noqa: BLE001 - a broken switch keeps the session
            self._writer.post_line(
                f"Switch to {entry.id} failed; keeping {self.current_entry.id}.", "error"
            )
            return
        from ...core.agent_sessions import remember_model_selection

        try:
            remember_model_selection(self._config_path, entry.id, self.current_thinking)
        except SnowError as err:
            self._writer.post_line(f"default model not saved ({err.code}).", "error")
        else:
            self._default_model_id = entry.id
        note = f"Switched to {entry.id}."
        if self.current_thinking is not None:
            note = f"Switched to {entry.id} ({self.current_thinking.label})."
        self._screen_reset.start(note)
        self._update_status_model()

    # ---- view toggles -----------------------------------------------------------

    def toggle_final_only(self) -> None:
        """ctrl+t / /view: later turns print only answers, errors and files."""
        self._writer.final_only = not self._writer.final_only
        self._update_status_model()

    def toggle_tool_detail(self) -> None:
        """ctrl+o: tool detail for the page and what follows; the status row reports it."""
        self._writer.tool_detail = not self._writer.tool_detail
        self._turn_tail.apply_detail()
        self._update_status_model()

    def action_chat_ctrl_c(self) -> None:
        self.handle_ctrl_c()

    def action_toggle_tool_detail(self) -> None:
        self.toggle_tool_detail()

    def action_toggle_view(self) -> None:
        self.toggle_final_only()
