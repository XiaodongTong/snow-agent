"""Textual chat composition, modal routing and global exit gestures."""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import Screen
from textual.widgets import Footer, Static

from ...core.errors import SnowError
from .commands import CHAT_COMMANDS
from .conversation import ChatScreen, ConversationView, _one_line
from .exit_keys import _EXIT_CONFIRM_TEXT, _EXIT_WINDOW_SECONDS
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
from .session import ChatSession
from .setup_hosts import ProviderSetupScreen
from .terminal import EofAwareLinuxDriver


def _default_models_path() -> Path:
    """The models.yaml location when no ``--config`` path was given.

    Same resolution rules as ``load_models_config(None)``: the
    ``SNOW_AGENT_CONFIG_DIR`` directory when set, otherwise ``~/.snow-agent``.
    """
    from ...core.agent_models import MODELS_FILENAME
    from ...core.config import ConfigStore

    return ConfigStore().base_dir / MODELS_FILENAME


class AgentTuiApp(App[None]):
    """Interactive conversation with the built-in agent loop."""

    ENABLE_COMMAND_PALETTE = False

    def get_default_screen(self) -> Screen:
        # ChatScreen guards MouseDown against stale compositor mappings
        # left behind by streaming Markdown updates (upstream #6643).
        return ChatScreen(id="_default")

    def get_driver_class(self) -> type:
        # Exit cleanly at end of input instead of spinning on a dead
        # descriptor (pseudo-terminal closed or stdin EOF).
        if sys.platform == "win32":
            return super().get_driver_class()
        return EofAwareLinuxDriver

    CSS = """
    #top-bar {
        height: auto;
        background: $panel;
        border-bottom: solid $accent 25%;
        padding: 0 1;
    }
    #header {
        height: auto;
        max-height: 2;
        color: $text;
        text-style: bold;
    }
    #workspace-bar {
        height: auto;
        max-height: 5;
        color: $text-muted;
    }
    #workspace-label {
        width: auto;
        margin-right: 1;
        color: $text-muted;
    }
    #workspace-path {
        width: 1fr;
        height: auto;
        color: $text-muted;
    }
    #conversation {
        height: 1fr;
        padding: 0 1;
    }
    #composer {
        height: auto;
        border-top: solid $panel;
        padding: 0 1;
    }
    #status {
        height: auto;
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
    #queue-view {
        height: auto;
        max-height: 4;
        color: $secondary;
        display: none;
    }
    #command-menu {
        height: auto;
        max-height: 8;
        background: $panel;
        border-top: solid $accent 40%;
        padding: 0 1;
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
        min-height: 3;
        max-height: 10;
        border: round $panel;
        background: $surface;
    }
    #input:focus {
        border: round $accent;
    }
    .turn {
        height: auto;
        margin-top: 1;
    }
    .user-msg {
        border-left: thick $accent;
        background: $panel 50%;
        color: $text;
        padding: 0 1;
    }
    .assistant-msg {
        margin-top: 1;
        padding: 0 1;
    }
    .assistant-interim {
        color: $text-muted;
        margin-top: 1;
        padding: 0 1;
    }
    .thinking {
        color: $text-muted;
        border-left: wide $panel;
        margin-top: 1;
        padding-left: 1;
    }
    .activity {
        color: $secondary;
        padding: 0 1;
    }
    .activity:focus {
        background: $accent 25%;
        color: $text;
        text-style: bold;
    }
    .tool-detail {
        color: $text-muted;
        border-left: wide $secondary;
        background: $panel 35%;
        margin-left: 2;
        padding: 0 1;
    }
    .turn-summary {
        color: $text-muted;
        padding: 0 1;
    }
    .turn-summary:focus {
        background: $accent 25%;
        color: $text;
        text-style: bold;
    }
    .note {
        color: $success;
        padding: 0 1;
    }
    .error {
        color: $error;
        border-left: thick $error;
        background: $error 10%;
        margin-top: 1;
        padding: 0 1;
    }
    """

    BINDINGS = [
        Binding("ctrl+c", "chat_ctrl_c", "Stop/Quit", show=True, priority=True),
        # view controls work regardless of which widget holds focus
        # (the input routes them itself, so they rarely reach here)
        Binding("ctrl+o", "toggle_turns", "Collapse", show=False),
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
        catalog_loader: Callable[[], Any] = _default_catalog_loader,
        model_lister: Callable[..., Any] = _default_model_lister,
        provider_saver: Callable[..., Any] = _default_provider_saver,
    ) -> None:
        super().__init__()
        self._entries = tuple(entries)
        self._tools = tools
        resolved_root = getattr(tools, "root", None)
        self._workspace = (
            resolved_root if isinstance(resolved_root, Path) else Path(workspace).resolve()
        )
        self._config_path = Path(config_path) if config_path is not None else _default_models_path()
        self._catalog_loader = catalog_loader
        self._model_lister = model_lister
        self._provider_saver = provider_saver
        self._status_widget = Static("", id="status", markup=False)
        self._queue_view = Static("", id="queue-view", markup=False)
        self._command_menu = VerticalScroll(id="command-menu")
        self._conversation = ConversationView(id="conversation", on_change=self._transcript_changed)
        self._input = ChatInput(self, self._command_menu, id="input")
        self._chat = ChatSession(
            entry,
            tools,
            thinking,
            session_factory,
            presentation=self._conversation,
            start_worker=lambda work: self.run_worker(work, group="turn", exit_on_error=False),
            defer=self.call_after_refresh,
            changed=self._session_changed,
            exit_chat=self.exit,
        )
        self._exit_window_open = False
        self._exit_prompt_text = _EXIT_CONFIRM_TEXT
        self._exit_timer: Any = None

    @property
    def turn_running(self) -> bool:
        """Whether a turn is currently running."""
        return self._chat.turn_running

    @property
    def queued_messages(self) -> tuple[str, ...]:
        """The follow-up messages waiting to run after the current turn."""
        return self._chat.queued_messages

    @property
    def queue_paused(self) -> bool:
        """Whether the queue is paused after a cancel or failure."""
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

    def workspace_text(self) -> str:
        return f"cwd {self._workspace}"

    def header_text(self) -> str:
        entry = self.current_entry
        parts = [f"{entry.id} · {entry.display_provider}"]
        if self.current_thinking is not None:
            # the label already reads "thinking: <intensity>"
            parts.append(self.current_thinking.label)
        if self._conversation.final_only:
            parts.append("final-only")
        if self._conversation.all_collapsed:
            parts.append("folded")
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
        return info

    # ---- layout -----------------------------------------------------------

    def compose(self) -> ComposeResult:
        with Vertical(id="top-bar"):
            yield Static(self.header_text(), id="header", markup=False)
            with Horizontal(id="workspace-bar"):
                yield Static("cwd", id="workspace-label", markup=False)
                yield Static(str(self._workspace), id="workspace-path", markup=False)
        yield self._conversation
        with Vertical(id="composer"):
            yield self._status_widget
            yield self._queue_view
            yield self._command_menu
            yield self._input
        yield Footer()

    def on_mount(self) -> None:
        self._input.focus()
        self._update_status()

    def on_unmount(self) -> None:
        self._chat.shutdown()

    def _transcript_changed(self) -> None:
        self._update_header()
        self._update_status()

    def _update_status(self) -> None:
        chat = self._chat
        queued = chat.queued_messages
        activity = chat.current_tool
        state_class = "status-idle"
        if self._exit_window_open:
            text = self._exit_prompt_text
            state_class = "status-exit"
        elif chat.stopping:
            text = "stopping…"
            state_class = "status-busy"
        elif chat.turn_running:
            state_class = "status-busy"
            if not chat.first_token_seen:
                text = "thinking…  ctrl+c stop"
            elif activity:
                text = f"tool: {activity}…  ctrl+c stop"
            else:
                text = "generating…  ctrl+c stop"
        elif chat.queue_paused and queued:
            text = f"paused ({len(queued)} queued) · enter resume · ↑ edit"
            state_class = "status-paused"
        elif chat.last_outcome == "failed":
            text = "failed · retry or /model"
            state_class = "status-error"
        elif chat.last_outcome == "cancelled":
            text = "stopped"
        else:
            text = "ready"
        if (
            queued
            and not chat.turn_running
            and not chat.queue_paused
            and not self._exit_window_open
        ):
            text += f" · {len(queued)} queued"
        if (
            self._conversation.unread
            and not self._conversation.following
            and not self._exit_window_open
        ):
            text += f" · ↓{self._conversation.unread} new (ctrl+end)"
        for cls in ("status-idle", "status-busy", "status-paused", "status-error", "status-exit"):
            self._status_widget.remove_class(cls)
        self._status_widget.add_class(state_class)
        self._status_widget.update(text)

    def _refocus_input(self) -> None:
        self._input.focus()

    def on_text_area_changed(self, event: Any) -> None:
        """Clear the last outcome when the draft changes."""
        if event.text_area is not self._input:
            return
        self._chat.clear_outcome()
        self._update_status()

    def on_key(self, event: Any) -> None:
        if event.key != "ctrl+c":
            self.cancel_exit_window()

    def on_mouse_down(self, _event: Any) -> None:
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

    def execute_command(self, text: str) -> None:
        name, _, argument = text.partition(" ")
        command = next((cmd for cmd in CHAT_COMMANDS if cmd["name"] == name), None)
        if command is None:
            self._conversation.post_line(
                f"unknown command {name!r} - /help lists commands; start"
                " the draft with '\\' to send it as plain text.",
                "error",
            )
            return
        getattr(self, command["action"])(argument.strip())

    def _command_exit(self, _argument: str) -> None:
        self._input.set_draft("")
        self.request_exit()

    def _command_help(self, _argument: str) -> None:
        self._input.set_draft("")
        self.open_key_help()

    def _command_model(self, argument: str) -> None:
        if self.turn_running:
            self._conversation.post_line(
                "Finish or cancel the current turn before switching models.", "note"
            )
            return
        self._input.set_draft("")
        self._open_model_flow(argument or None)

    def _command_connect(self, _argument: str) -> None:
        if self.turn_running:
            self._conversation.post_line(
                "Finish or cancel the current turn before adding a provider.", "note"
            )
            return
        self._input.set_draft("")
        self._open_connect_flow()

    def _command_skills(self, argument: str) -> None:
        self._input.set_draft("")
        lister = getattr(self._tools, "list_skills", None)
        if not callable(lister):
            self._conversation.post_line(
                "skills are not available in this session.", "note"
            )
            return
        catalog = lister()
        if argument:
            entry = catalog.find(argument)
            if entry is None:
                available = ", ".join(item.name for item in catalog.entries) or "(none)"
                self._conversation.post_line(
                    f"/skills: no skill named {argument!r}; available: {available}.",
                    "error",
                )
                return
            self._conversation.post_line(
                f"skill {entry.name} [{entry.source}] triggered.", "note"
            )
            self.submit_message(f"Load the skill '{entry.name}' and follow its instructions.")
            return
        lines = ["skills (use /skills <name> to run):"]
        for entry in catalog.entries:
            lines.append(f"  {entry.name} [{entry.source}]")
            if entry.description:
                lines.append(f"    {entry.description}")
        if catalog.skipped:
            lines.append(
                f"  ({len(catalog.skipped)} damaged skill directory(ies) skipped)"
            )
        self._conversation.post_line("\n".join(lines), "note")

    def _command_view(self, _argument: str) -> None:
        self._input.set_draft("")
        self.toggle_final_only()

    def _command_clear(self, _argument: str) -> None:
        if self.turn_running or self.queued_messages:
            self._conversation.post_line(
                "Stop the turn (ctrl+c) and recall queued messages (up) before /clear.", "note"
            )
            return
        self._input.set_draft("")
        self._chat.clear_context()
        self._input.reset_recall()
        self._conversation.clear()
        self._conversation.post_line("conversation cleared - model context reset.", "note")

    def submit_message(self, text: str) -> None:
        self._chat.submit(text)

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
        self._refocus_input()

    def open_key_help(self) -> None:
        self.push_screen(
            HelpScreen(self._session_info(), self.cancel_exit_window),
            lambda _r: self._refocus_input(),
        )

    def handle_ctrl_c(self) -> None:
        if self._exit_window_open:
            self._chat.request_exit(immediate=True)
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
            self._chat.request_stop()
            self._open_exit_window(f"已中断本轮，{_EXIT_CONFIRM_TEXT}")
            return
        self._input.close_menu()
        draft = self._input.text
        if draft:
            self._input.record_history(draft)
            self._input.set_draft("")
            self._conversation.post_line("draft cleared - up recalls it.", "note")
        self._open_exit_window(_EXIT_CONFIRM_TEXT)

    def _expire_exit_window(self) -> None:
        self._exit_window_open = False
        self._exit_prompt_text = _EXIT_CONFIRM_TEXT
        self._exit_timer = None
        self._sync_modal_exit_hint(None)
        self._update_status()

    def request_exit(self) -> None:
        self.cancel_exit_window()
        self._chat.request_exit()

    def _session_changed(self) -> None:
        self._refresh_queue_view()
        self._update_status()

    def _refresh_queue_view(self) -> None:
        view = self._queue_view
        queued = self.queued_messages
        if not queued:
            view.update("")
            view.display = False
            return
        lines = [
            f"queued [{index + 1}] {_one_line(text)}"
            for index, text in enumerate(queued[:3])
        ]
        if len(queued) > 3:
            lines.append(f"  … +{len(queued) - 3} more")
        view.update("\n".join(lines))
        view.display = True

    def _open_model_flow(self, argument: str | None) -> None:
        """/model [ID]: searchable picker, or direct switch by id."""
        if argument:
            entry = next((item for item in self._entries if item.id == argument), None)
            if entry is None:
                self._conversation.post_line(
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
            self._refocus_input()
            return
        entry, thinking = result
        self._switch_entry(entry, thinking)
        self._refocus_input()

    def _push_thinking_flow(self, entry: Any) -> None:
        """Open the thinking picker for ``entry`` and apply on confirm."""
        from ...core.agent_models import thinking_choices

        choices = thinking_choices(entry)
        if not choices:
            self._switch_entry(entry, None)
            self._refocus_input()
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
            self._refocus_input()

        return _apply

    def _model_groups(self) -> list[tuple[str, tuple[Any, ...]]]:
        from ...core.agent_models import group_by_provider

        return group_by_provider(self._entries)

    # ---- /connect: add a provider inside the chat ----------------------------

    def _open_connect_flow(self) -> None:
        """/connect: the guided provider wizard as a modal screen.

        Opening it protects the config file before any key can be typed:
        the wizard writes inline ``api_key`` values into models.yaml, and
        the running session must never expose that file to the file
        tools. The wizard shares the first-run flow (same catalog,
        discovery and merge semantics) and targets the models.yaml this
        session actually loaded, so ``--config`` and the config-dir
        environment variable are honoured.
        """
        adder = getattr(self._tools, "add_sensitive_paths", None)
        if callable(adder):
            adder([self._config_path])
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
        self._refocus_input()
        if not isinstance(result, Path):
            return  # cancelled or backed out: session and config untouched
        self._absorb_saved_config(result)

    def _absorb_saved_config(self, path: Path) -> None:
        """Refresh the session after /connect saved a provider.

        Reloads the saved document (re-validated by the normal parser),
        replaces the picker's entry list and extends the sensitive-path
        protection with the new key paths - an inline key makes the
        config file itself sensitive. The active session keeps the
        current model and conversation until the user switches via
        /model.
        """
        from ...core.agent_models import load_models_config

        try:
            config = load_models_config(path)
        except SnowError as err:
            self._conversation.post_line(
                f"/connect: saved {path.name} but it failed to reload"
                f" ({err.code}); restart snow-agent to pick it up.",
                "error",
            )
            return
        before = {entry.id for entry in self._entries}
        self._entries = tuple(config.entries)
        adder = getattr(self._tools, "add_sensitive_paths", None)
        if callable(adder):
            adder([entry.api_key_path for entry in config.entries])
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
        self._conversation.post_line(note, "note")

    def _switch_entry(self, entry: Any, thinking: Any) -> None:
        """Apply a confirmed model selection to the current conversation."""
        try:
            if not self._chat.switch_model(entry, thinking):
                return
        except SnowError as err:
            self._conversation.post_line(
                f"Switch to {entry.id} failed ({err.code}); keeping {self.current_entry.id}.",
                "error",
            )
            return
        except Exception:  # noqa: BLE001 - a broken switch keeps the session
            self._conversation.post_line(
                f"Switch to {entry.id} failed; keeping {self.current_entry.id}.", "error"
            )
            return
        self._update_header()
        note = f"Switched to {entry.id}."
        if thinking is not None:
            note = f"Switched to {entry.id} ({thinking.label})."
        self._conversation.post_line(note, "note")

    def toggle_final_only(self) -> None:
        self._conversation.toggle_final_only()
        self._update_header()

    def toggle_completed_turns(self) -> None:
        self._conversation.toggle_completed_turns()

    def scroll_conversation(self, direction: str) -> None:
        self._conversation.scroll_conversation(direction)

    def _update_header(self) -> None:
        try:
            self.query_one("#header", Static).update(self.header_text())
        except Exception:  # noqa: BLE001 - before compose or during teardown
            pass

    def action_chat_ctrl_c(self) -> None:
        self.handle_ctrl_c()

    def action_toggle_turns(self) -> None:
        self.toggle_completed_turns()

    def action_toggle_view(self) -> None:
        self.toggle_final_only()
