"""Inline chat composition: transcript into the scrollback, small live region.

The app never takes over the screen: it runs inline (no alternate screen) and
finalizes transcript output into the terminal's normal
buffer via :meth:`AgentTuiApp.write_transcript`, so the terminal's own
scrollback, scrollbar and selection handle history. Only a small live region
at the end of the buffer belongs to the app: queued messages, the slash
menu, the draft input, the status row and the context row.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from rich.cells import cell_len
from rich.control import Control
from rich.style import Style
from rich.text import Text
from textual.app import WINDOWS, App, ComposeResult
from textual.binding import Binding
from textual.color import Color, ColorParseError
from textual.containers import Horizontal, VerticalScroll
from textual.geometry import Offset
from textual.widgets import Static

from ...core.agent_usage import format_status_usage, format_usage_detail, resolve_context_window
from ...core.errors import SnowError
from .commands import CHAT_COMMANDS
from .exit_keys import _EXIT_CONFIRM_TEXT, _EXIT_WINDOW_SECONDS
from .goal_commands import goal_info_line, goal_status_view, goal_steering_lines, run_goal_command
from .input import ChatInput
from .pickers import (
    _THINKING_CANCEL,
    _THINKING_DEFAULT,
    HelpScreen,
    HistorySearchScreen,
    ModelPickerScreen,
    ThinkingPickerScreen,
)
from .provider_setup import (
    _default_catalog_loader,
    _default_model_lister,
    _default_provider_saver,
)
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
from .terminal import EofAwareLinuxInlineDriver
from .transcript import TranscriptPalette, TranscriptWriter
from .turn_tail import TurnTail

#: The context row's fixed key hints (right side).
_CONTEXT_HINTS = "? help · ctrl+r history · ctrl+o tool detail · ctrl+t final-only"


def _one_line(text: str) -> str:
    first, *rest = text.splitlines() or [""]
    return first[:60] + "…" if rest or len(first) > 60 else first


def _default_models_path() -> Path:
    """The models.yaml location when no ``--config`` path was given.

    Same resolution rules as ``load_models_config(None)``: the
    ``SNOW_AGENT_CONFIG_DIR`` directory when set, otherwise ``~/.snow-agent``.
    """
    from ...core.agent_models import MODELS_FILENAME
    from ...core.config import ConfigStore

    return ConfigStore().base_dir / MODELS_FILENAME


class AgentTuiApp(App[None]):
    """Interactive conversation with the built-in agent loop, run inline."""

    ENABLE_COMMAND_PALETTE = False

    #: No blank line between the transcript and the live region: with any
    #: padding the exit path would eat the last transcript lines instead of
    #: erasing only the region.
    INLINE_PADDING = 0

    def _build_driver(
        self, headless: bool, inline: bool, mouse: bool, size: tuple[int, int] | None
    ) -> Any:
        # Textual hard-codes the inline driver when running inline; keep the
        # choice but swap in the stdout/EOF/IME-aware inline variant.
        if headless or not inline or WINDOWS:
            return super()._build_driver(headless, inline, mouse, size)
        from textual import constants

        return EofAwareLinuxInlineDriver(
            self, debug=constants.DEBUG, mouse=mouse, size=size
        )

    CSS = """
    Screen {
        height: auto;
        &:inline {
            border-top: none;
            border-bottom: none;
        }
    }
    #queue-view {
        height: auto;
        max-height: 4;
        color: $secondary;
        display: none;
    }
    #command-menu {
        height: auto;
        max-height: 5;
        background: $panel;
        padding: 0 1;
        overflow-y: auto;
        scrollbar-size: 0 0;
        display: none;
    }
    #command-menu .cmd {
        color: $text-muted;
    }
    #command-menu .cmd-sel {
        background: $accent 30%;
        color: $text;
    }
    #input {
        height: auto;
        min-height: 1;
        max-height: 8;
        border: none;
        border-left: thick $accent 60%;
        background: $panel;
        padding: 0 1;
    }
    #status-row {
        height: 1;
    }
    #status {
        width: 1fr;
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
        color: $text-muted;
    }
    #status-model.ctx-warn {
        color: $warning;
    }
    #status-model.ctx-critical {
        color: $error;
    }
    #context-row {
        height: 1;
    }
    #workspace {
        width: 1fr;
        min-width: 12;
        height: 1;
        overflow: hidden;
        color: $text-muted;
    }
    #hints {
        width: auto;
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
        self._entries = tuple(entries)
        self._tools = tools
        resolved_root = getattr(tools, "root", None)
        self._workspace = (
            resolved_root if isinstance(resolved_root, Path) else Path(workspace).resolve()
        )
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
        self._status_widget = Static("", id="status", markup=False)
        self._status_model_widget = Static("", id="status-model", markup=False)
        self._queue_view = Static("", id="queue-view", markup=False)
        self._command_menu = VerticalScroll(id="command-menu")
        self._input = ChatInput(self, self._command_menu, id="input")
        self._transcript_chunks: list[str] = []
        self._turn_tail = TurnTail(
            self.write_transcript_or_sink, self._page_budget, self._theme_style
        )
        self._writer = TranscriptWriter(
            self._turn_tail.emit,
            width=max(1, self.size.width),
            palette=self._transcript_palette(),
        )
        self._turn_tail.attach(self._writer)
        self._writer.on_thinking = self._turn_tail.handle_thinking
        self._writer.on_tool_row = self._turn_tail.handle_tool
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
        )
        self._exit_window_open = False
        self._exit_prompt_text = _EXIT_CONFIRM_TEXT
        self._exit_timer: Any = None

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

    def workspace_text(self) -> str:
        return f"cwd {self._workspace}"

    def header_text(self) -> str:
        """Banner title tail: model, provider and thinking label."""
        entry = self.current_entry
        parts = [f"{entry.id} · {entry.display_provider}"]
        if self.current_thinking is not None:
            # the label already reads "thinking: <intensity>"
            parts.append(self.current_thinking.label)
        return " · ".join(parts)

    def _session_info(self) -> str:
        entry = self.current_entry
        info = (
            f"model: {entry.id}\n"
            f"provider: {entry.display_provider}  protocol: {entry.protocol}\n"
            f"workspace: {self._workspace}"
        )
        if self.current_thinking is not None:
            info += f"\n{self.current_thinking.label}"
        persistence = self._persistence
        if persistence is not None:
            if persistence.persisted:
                info += f"\nsession: {persistence.session_id} ({persistence.turn_count} turns)"
            else:
                info += f"\nsession: {persistence.session_id} (new, unsaved)"
        if self._writer.final_only:
            info += "\nview: final-only"
        if self._writer.tool_detail:
            info += "\nview: tool detail"
        goal_line = goal_info_line(self._chat)
        if goal_line:
            info += f"\n{goal_line}"
        return info

    # ---- layout -----------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield self._queue_view
        yield self._command_menu
        yield self._turn_tail
        yield self._input
        with Horizontal(id="status-row"):
            yield self._status_widget
            yield self._status_model_widget
        with Horizontal(id="context-row"):
            yield Static(self.workspace_text(), id="workspace", markup=False)
            yield Static(_CONTEXT_HINTS, id="hints", markup=False)

    def on_mount(self) -> None:
        self._writer.width = max(1, self.size.width)
        self._input.focus()
        self._update_status()
        self._update_status_model()
        self.call_after_refresh(self._sync_workspace_label)
        from ... import __version__

        title = f"snow-agent {__version__} · {self.header_text()}"
        self._writer.banner(title, str(self._workspace))
        if self._initial_turns:
            self._writer.replay_session(
                self._current_session_id() or "",
                self._initial_turns,
                total_turns=self._total_turns,
                model_id=self.current_entry.id,
            )
        for note in self._startup_notes:
            self._writer.post_line(note, "note")
        self._writer.visual_thinking = not self.is_headless

    def on_unmount(self) -> None:
        self._chat.shutdown()

    def on_resize(self, event: Any) -> None:
        self._writer.width = max(1, event.size.width)
        self.fit_page()
        self.call_after_refresh(self._sync_workspace_label)

    def _sync_workspace_label(self) -> None:
        """Keep the workspace on one context row, ellipsized when too long."""
        try:
            widget = self.query_one("#workspace", Static)
        except Exception:  # noqa: BLE001 - before compose or during teardown
            return
        label = self.workspace_text()
        width = widget.region.width
        if width > 0 and cell_len(label) > width:
            cut = max(1, width - cell_len("cwd ") - 1)
            label = f"cwd {str(self._workspace)[:cut]}…"
        widget.update(label)

    # ---- transcript output ----------------------------------------------------
    #
    # Verified inline mechanics: back to the region's top-left, print the chunk
    # with each row clearing its line, then force an immediate region repaint.
    # No erase to the screen end: a page that fills the terminal turns it into
    # a full clear, which tmux keeps in its scrollback. UI thread only; turn
    # events are presented there already.

    def write_transcript_or_sink(self, chunk: str) -> None:
        """TranscriptWriter emit sink: print live inline, buffer headless only.

        A real inline session must not accumulate the whole transcript in
        memory - the terminal's scrollback owns the history - so the chunk
        buffer (the ``transcript_text`` test sink) only fills when there is
        no live driver to print to, i.e. in headless pilot runs.
        """
        driver = self._driver
        if driver is None or self.is_headless or self._closed or not self._running:
            self._transcript_chunks.append(chunk)
            return
        self.write_transcript(chunk)

    def write_transcript(self, chunk: str) -> None:
        """Write a newline-terminated chunk above the live region (UI thread)."""
        driver = self._driver
        if driver is None or self.is_headless or self._closed or not self._running:
            return
        if not chunk.endswith("\n"):
            chunk += "\n"
        px, py = self._previous_cursor_position
        driver.write(Control.move(-px, -py).segment.text)  # back to region top-left
        driver.write("\x1b[0m\r")
        driver.write(chunk.replace("\n", "\x1b[K\n"))
        self._previous_cursor_position = Offset(0, 0)
        driver.flush()
        self.screen._compositor_refresh()

    def _page_budget(self) -> int:
        used = 2  # status and context rows
        for widget in (self._queue_view, self._command_menu, self._input):
            if widget.display:
                used += widget.size.height
        return max(6, self.size.height - used)

    def fit_page(self) -> None:
        self._turn_tail.fit()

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

    def _transcript_palette(self) -> TranscriptPalette:
        """Map the running theme's colors onto transcript block styles."""
        muted = self._theme_style("foreground", dim=True)
        return TranscriptPalette(
            user=self._theme_style("accent"),
            steer=self._theme_style("accent"),
            banner=muted,
            thinking=muted,
            detail=muted,
            divider=muted,
            tool=self._theme_style("secondary"),
            note=self._theme_style("success"),
            files=self._theme_style("success"),
            error=self._theme_style("error"),
        )

    # ---- status rows ----------------------------------------------------------

    def _pending_counts(self) -> str:
        """`1 steer, 2 queued`-style counts of the pending inbox items."""
        parts = []
        if self._chat.pending_steers:
            parts.append(f"{len(self._chat.pending_steers)} steer")
        if self._chat.pending_queues:
            parts.append(f"{len(self._chat.pending_queues)} queued")
        return ", ".join(parts)

    def _update_status(self) -> None:
        chat = self._chat
        has_pending = chat.has_pending_inbox
        activity = chat.current_tool
        state_class = "status-idle"
        # The model badge takes its columns first; the goal text adapts to
        # what remains so its ctrl+c / resume hint is never the part cut off.
        goal_view = goal_status_view(chat, width=self.size.width - len(self._model_status_text()))
        if self._exit_window_open:
            text = self._exit_prompt_text
            state_class = "status-exit"
        elif goal_view is not None:
            text, state_class = goal_view
        elif chat.stopping:
            text = "stopping…"
            state_class = "status-busy"
        elif chat.turn_running:
            state_class = "status-busy"
            if activity:
                activity_label = f"tool: {activity}…"
            elif chat.first_token_seen:
                activity_label = "generating…"
            else:
                activity_label = "thinking…"
            # Narrow terminals keep only the stop hint; the steer / queue
            # gestures stay documented in /help.
            if self.size.width and self.size.width < 68:
                text = f"{activity_label}  ctrl+c stop"
            else:
                text = f"{activity_label}  enter steer · ctrl+n queue · ctrl+c stop"
        elif chat.queue_paused and has_pending:
            text = f"paused ({self._pending_counts()}) · enter resume · ↑ edit"
            if chat.pending_queues and not chat.pending_steers:
                text += " · ctrl+p steer"
            state_class = "status-paused"
        elif chat.last_outcome == "failed":
            text = "failed · retry or /model"
            state_class = "status-error"
        elif chat.last_outcome == "cancelled":
            text = "stopped"
        else:
            text = "ready"
        if (
            has_pending
            and not chat.turn_running
            and not chat.queue_paused
            and not self._exit_window_open
        ):
            text += f" · {self._pending_counts()}"
        for cls in ("status-idle", "status-busy", "status-paused", "status-error", "status-exit"):
            self._status_widget.remove_class(cls)
        self._status_widget.add_class(state_class)
        self._status_widget.update(text)

    def _model_status_text(self) -> str:
        """The model badge: model id, thinking, view flags and usage."""
        parts = [self.current_entry.id]
        if self.current_thinking is not None:
            parts.append(self.current_thinking.label)
        if self._writer.final_only:
            parts.append("final-only")
        if self._writer.tool_detail:
            parts.append("tool-detail")
        snapshot = getattr(self._chat, "usage_snapshot", None)
        badge = format_status_usage(snapshot) if snapshot is not None else None
        if badge:
            parts.append(badge)
        return " · ".join(parts)

    def _update_status_model(self) -> None:
        snapshot = getattr(self._chat, "usage_snapshot", None)
        for cls in ("ctx-warn", "ctx-critical"):
            self._status_model_widget.remove_class(cls)
        if snapshot is not None and snapshot.context_ratio is not None:
            if snapshot.context_ratio >= 0.95:
                self._status_model_widget.add_class("ctx-critical")
            elif snapshot.context_ratio >= 0.80:
                self._status_model_widget.add_class("ctx-warn")
        self._status_model_widget.update(self._model_status_text())

    def _session_changed(self) -> None:
        self._refresh_queue_view()
        self.fit_page()
        self._update_status()
        self._update_status_model()

    def _refresh_queue_view(self) -> None:
        view = self._queue_view
        steering = goal_steering_lines(self._chat)
        if steering is not None:
            content = Text()
            accent = self._theme_style("accent")
            for index, line in enumerate(steering):
                if index:
                    content.append("\n")
                content.append(line, style=accent)
            view.update(content)
            view.display = True
            return
        items = self.pending_items
        if not items:
            view.update("")
            view.display = False
            return
        steers = len(self.pending_steers)
        accent = self._theme_style("accent")
        secondary = self._theme_style("secondary")
        content = Text()
        for index, item in enumerate(items[:3]):
            if index:
                content.append("\n")
            if index < steers:
                # Steers inject at the next safe step boundary of the
                # running turn; the label text keeps them identifiable
                # even without color.
                content.append(f"steer [{index + 1}] ", style=accent)
            else:
                content.append(
                    f"queue [{index - steers + 1}] ", style=secondary
                )
            content.append(_one_line(item.text))
        if len(items) > 3:
            content.append(f"\n  … +{len(items) - 3} more")
        view.update(content)
        view.display = True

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
            if isinstance(self.screen, ProviderSetupScreen):
                # The /connect wizard owns its quit flow: first press
                # prompts, second press dismisses back to the chat with
                # nothing saved.
                self.screen.handle_setup_ctrl_c()
                return
            self._open_exit_window(_EXIT_CONFIRM_TEXT)
            return
        if self.turn_running:
            goal_pause = self._chat.goal_running
            self._chat.request_stop()
            if goal_pause:
                self._open_exit_window("已暂停 Goal，再按一次 Ctrl+C 退出")
            else:
                self._open_exit_window(f"已中断本轮，{_EXIT_CONFIRM_TEXT}")
            return
        self._input.close_menu()
        draft = self._input.text
        if draft:
            self._input.record_history(draft)
            self._input.set_draft("")
            self._writer.post_line("draft cleared - up recalls it.", "note")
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
                f"unknown command {name!r} - /help lists commands; start"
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
            self._writer.post_line(
                "usage tracking is not available in this session.", "note"
            )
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
        for line in detail.splitlines():
            self._writer.post_line(line, "note")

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
            self._writer.post_line("skills are not available in this session.", "note")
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
        lines = ["skills (use /skills <name> to run):"]
        for entry in catalog.entries:
            lines.append(f"  {entry.name} [{entry.source}]")
            if entry.description:
                lines.append(f"    {entry.description}")
        if catalog.skipped:
            lines.append(f"  ({len(catalog.skipped)} damaged skill directory(ies) skipped)")
        self._writer.post_line("\n".join(lines), "note")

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
        self._start_fresh_session("conversation cleared · model context reset")

    def _command_new(self, _argument: str) -> None:
        """/new: fresh unsaved session; a saved previous session stays on disk."""
        if self._session_switch_blocked("switch sessions"):
            return
        self._input.set_draft("")
        self._start_fresh_session("new session · model context reset")

    def _session_switch_blocked(self, action: str) -> bool:
        if self.turn_running or self._chat.has_pending_inbox:
            self._writer.post_line(
                f"Stop the turn (ctrl+c) and recall pending messages (up)"
                f" before you {action}.",
                "note",
            )
            return True
        return False

    def _start_fresh_session(self, divider_text: str) -> None:
        previous = None
        persistence = self._persistence
        if persistence is not None and persistence.persisted:
            previous = persistence.session_id
        self._chat.start_new_session()
        self._input.reset_recall()
        self._writer.divider(divider_text)
        if previous:
            self._writer.post_line(f"previous session {previous} kept on disk.", "note")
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
        if not sessions:
            self._writer.post_line("No saved agent sessions yet.", "note")
            return
        self._writer.post_line(
            format_sessions_listing(sessions, self._current_session_id(), show_cwd=show_all),
            "note",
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
        if entry.id == self.current_entry.id and self.current_thinking is not None:
            preselect = next(
                (
                    index + 1
                    for index, choice in enumerate(choices)
                    if choice.label == self.current_thinking.label
                ),
                0,
            )
        else:
            preselect = 0
        self.push_screen(
            ThinkingPickerScreen(entry.id, choices, preselect, self.cancel_exit_window),
            self._thinking_flow_result(entry),
        )

    def _thinking_flow_result(self, entry: Any) -> Callable[[Any], None]:
        def _apply(choice: Any) -> None:
            if choice is _THINKING_CANCEL:
                return  # cancelled: nothing changes
            thinking = None if choice is _THINKING_DEFAULT else choice
            self._switch_entry(entry, thinking)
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
                f"Saved {listed} to {path.name}; model list refreshed -"
                " current model kept, /model to switch."
            )
        else:
            note = (
                f"Updated {path.name} ({len(config.entries)} models);"
                " model list refreshed - current model kept, /model to"
                " switch."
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
        self._writer.post_line(format_search_listing(result), "note")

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
        self._update_status_model()
        note = f"Switched to {entry.id}."
        if thinking is not None:
            note = f"Switched to {entry.id} ({thinking.label})."
        self._writer.post_line(note, "note")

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
