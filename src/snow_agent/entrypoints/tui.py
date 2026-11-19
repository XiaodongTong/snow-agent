"""Interactive TUI agent entry point.

Invoking ``snow-agent`` with no arguments in an interactive terminal, or
``snow-agent agent chat``, launches this TUI. It drives the core
:class:`~snow_agent.core.agent_loop.AgentSession` directly: the conversation
streams the model's answer into a Markdown widget, shows tool activity lines,
and reports the files a turn created. One turn runs at a time; ctrl+j sends
the input, ctrl+c cancels a running turn (or quits when idle). Follow-up
turns reuse the same session; switching the model in the header select opens
a new conversation and never replays the old provider's history.

textual and the core agent modules are imported lazily — importing this
module (and therefore every CLI call that reads help) never loads them. The
textual ``App`` classes are defined on first access of ``AgentTuiApp`` /
``SetupNoticeApp`` through the module ``__getattr__`` below.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

from ..core.errors import SnowError

#: Attributes materialised on first access by the module ``__getattr__``.
_LAZY_APP_ATTRS = ("AgentTuiApp", "SetupNoticeApp")


def __getattr__(name: str) -> Any:
    if name in _LAZY_APP_ATTRS:
        _load_app_classes()
        return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _app_class(name: str) -> Any:
    """The lazily defined App class; textual is imported on first call."""
    _load_app_classes()
    return globals()[name]


def _default_session_factory(entry: Any, tools: Any) -> Any:
    """Build the real AgentSession; tests inject their own factory instead."""
    from ..core.agent_loop import AgentSession

    return AgentSession(entry, tools)


def _terminal_is_interactive() -> bool:
    try:
        stdin_tty = bool(sys.stdin is not None and sys.stdin.isatty())
        stdout_tty = bool(sys.stdout is not None and sys.stdout.isatty())
    except (OSError, ValueError, AttributeError):
        return False
    return stdin_tty and stdout_tty


def _print_structured_error(err: SnowError) -> None:
    from ..cli.render import render_error

    render_error(err)


def launch(
    argv: list[str],
    config_path: str | None = None,
    model_id: str | None = None,
    cwd: str | None = None,
) -> int:
    """Launch the interactive TUI agent; returns the process exit code."""
    del argv  # positional arguments carry no options; the rest arrive as keywords
    if not _terminal_is_interactive():
        _print_structured_error(
            SnowError(
                "agent_chat_not_interactive",
                "The interactive assistant needs an interactive terminal.",
                next_steps=(
                    "Run 'snow-agent agent run --task TEXT [--json]' for"
                    " non-interactive one-shot tasks.",
                ),
            )
        )
        return 1
    from ..core.agent_models import load_models_config, select_model

    try:
        config = load_models_config(config_path)
        entry = select_model(config, model_id)
    except SnowError as err:
        if err.code == "model_config_missing":
            return _run_setup_notice(err)
        _print_structured_error(err)
        return 1
    workspace = Path(cwd) if cwd is not None else Path(os.getcwd())
    from ..core.agent_tools import WorkspaceTools

    try:
        # Every configured key file is protected for the whole session, so a
        # later model switch cannot expose another entry's key file.
        tools = WorkspaceTools(
            workspace, sensitive_paths=[item.api_key_path for item in config.entries]
        )
    except SnowError as err:
        _print_structured_error(err)
        return 1
    app = _app_class("AgentTuiApp")(
        entries=config.entries,
        entry=entry,
        tools=tools,
        workspace=workspace,
        session_factory=_default_session_factory,
    )
    app.run()
    code = getattr(app, "return_code", 0)
    return code if isinstance(code, int) else 0


def _run_setup_notice(err: SnowError) -> int:
    """Show the friendly first-run screen for a missing model configuration."""
    path = str(err.details.get("config_path", err.message))
    lines = [
        "Welcome to the snow-agent assistant.",
        "",
        f"No model configuration was found at {path}.",
        "",
        "Create a models.yaml file there with a top-level 'models' list, then run",
        "'snow-agent agent models --help' to see the supported fields and",
        "'snow-agent agent models' to verify the configuration.",
        "",
        "Press q or ctrl+c to exit.",
    ]
    app = _app_class("SetupNoticeApp")(lines)
    app.run()
    return 0


def _load_app_classes() -> None:
    """Define the textual App classes once, on first use (imports textual)."""
    global _APP_LOADED
    if globals().get("_APP_LOADED"):
        return
    from textual.app import App, ComposeResult
    from textual.binding import Binding
    from textual.containers import VerticalScroll
    from textual.widgets import Footer, Markdown, Select, Static, TextArea

    class AgentTuiApp(App[None]):
        """Interactive conversation with the built-in agent loop."""

        CSS = """
        #header {
            height: auto;
            padding: 0 1;
            background: $panel;
        }
        #model-select {
            height: auto;
            margin: 0 1;
        }
        #conversation {
            height: 1fr;
            padding: 0 1;
        }
        #input {
            height: 6;
        }
        .user-msg {
            color: $accent;
            margin-top: 1;
        }
        .assistant-msg {
            margin-top: 1;
        }
        .note {
            color: $success;
            margin-top: 1;
        }
        .activity {
            color: $secondary;
            margin-top: 1;
        }
        .error {
            color: $error;
            margin-top: 1;
        }
        """

        BINDINGS = [
            Binding("ctrl+j", "send", "Send"),
            Binding("ctrl+c", "cancel_or_quit", "Cancel/Quit"),
        ]

        def __init__(
            self,
            *,
            entries: Any,
            entry: Any,
            tools: Any,
            workspace: Path,
            session_factory: Any,
        ) -> None:
            super().__init__()
            self._entries = tuple(entries)
            self._entry = entry
            self._tools = tools
            self._workspace = workspace
            self._session_factory = session_factory
            self._session = session_factory(entry, tools)
            self._turn_running = False
            self._switching = False
            self._activity: dict[str, tuple[str, Static]] = {}

        # ---- test/caller surface ------------------------------------------------

        @property
        def turn_running(self) -> bool:
            """Whether a turn is currently running."""
            return self._turn_running

        @property
        def current_entry(self) -> Any:
            """The model entry the active session talks to."""
            return self._entry

        @property
        def session(self) -> Any:
            """The active conversation session."""
            return self._session

        def header_text(self) -> str:
            entry = self._entry
            return (
                f"model: {entry.id}   provider: {entry.provider}   "
                f"protocol: {entry.protocol}   workspace: {self._workspace}"
            )

        # ---- layout -----------------------------------------------------------

        def compose(self) -> ComposeResult:
            yield Static(self.header_text(), id="header")
            yield Select(
                [(model.id, model.id) for model in self._entries],
                value=self._entry.id,
                prompt="model",
                allow_blank=False,
                id="model-select",
            )
            yield VerticalScroll(id="conversation")
            yield TextArea("", id="input")
            yield Footer()

        def on_mount(self) -> None:
            self.query_one("#input", TextArea).focus()

        @property
        def _conversation(self) -> VerticalScroll:
            return self.query_one("#conversation", VerticalScroll)

        @property
        def _input(self) -> TextArea:
            return self.query_one("#input", TextArea)

        @property
        def _select(self) -> Select:
            return self.query_one("#model-select", Select)

        # ---- conversation blocks -----------------------------------------------

        def _post(self, widget: Static | Markdown) -> None:
            self._conversation.mount(widget)
            self.call_after_refresh(self._conversation.scroll_end, animate=False)

        def _post_user_message(self, text: str) -> None:
            self._post(Static(text, classes="user-msg", markup=False))

        def _post_line(self, text: str, classes: str) -> Static:
            widget = Static(text, classes=classes, markup=False)
            self._post(widget)
            return widget

        def _render_error_block(self, code: str, message: str, next_steps: Any) -> None:
            lines = [f"error[{code}]: {message}"]
            lines.extend(f"  next: {step}" for step in next_steps or ())
            self._post_line("\n".join(lines), "error")

        def _post_files_note(self, files: Any) -> None:
            if files:
                note = "files: " + ", ".join(files)
            else:
                note = "no files created"
            self._post_line(note, "note")

        def _post_activity(self, name: str, call_id: str) -> None:
            self._activity[call_id] = (name, self._post_line(f"→ {name}", "activity"))

        def _finish_activity(self, event: Any) -> None:
            entry = self._activity.pop(event.call_id, None)
            if entry is None:
                return
            name, widget = entry
            if event.ok:
                widget.update(f"→ {name} ok")
            else:
                widget.update(f"→ {name} failed ({event.error_code})")

        def _abandon_activity(self, label: str) -> None:
            for name, widget in self._activity.values():
                widget.update(f"→ {name} {label}")
            self._activity.clear()

        # ---- turn lifecycle ------------------------------------------------------

        async def action_send(self) -> None:
            if self._turn_running:
                return
            text = self._input.text.strip()
            if not text:
                return
            self._input.text = ""
            self._input.read_only = True
            self._select.disabled = True
            self._turn_running = True
            self._post_user_message(text)
            self.run_worker(self._turn_worker(text), group="turn", exit_on_error=False)

        def action_cancel_or_quit(self) -> None:
            if self._turn_running:
                self._session.cancel()
            else:
                self.exit()

        async def _turn_worker(self, text: str) -> None:
            from ..core.agent_loop import (
                TextDelta,
                ToolCallFinished,
                ToolCallStarted,
                TurnCancelled,
                TurnFailed,
                TurnFinished,
            )
            from ..core.agent_models import read_api_key
            from ..core.logutil import log_event

            log_event("agent_turn_start", model=self._entry.id)
            try:
                try:
                    api_key = read_api_key(self._entry)
                except SnowError as err:
                    self._render_error_block(err.code, err.message, err.next_steps)
                    self._post_files_note(())
                    log_event(
                        "agent_turn_end",
                        model=self._entry.id,
                        outcome="failed",
                        code=err.code,
                    )
                    return
                markdown = Markdown("", classes="assistant-msg")
                parts: list[str] = []
                try:
                    # Await the mount: Markdown._on_mount re-runs update with
                    # the constructor source, so streaming must start only
                    # afterwards. A mount failure lands in the handler below
                    # so the turn still reports an error and re-enables input.
                    await self._conversation.mount(markdown)
                    self.call_after_refresh(self._conversation.scroll_end, animate=False)
                    async for event in self._session.run_turn(text, api_key):
                        if isinstance(event, TextDelta):
                            parts.append(event.text)
                            await markdown.update("".join(parts))
                        elif isinstance(event, ToolCallStarted):
                            self._post_activity(event.name, event.call_id)
                        elif isinstance(event, ToolCallFinished):
                            self._finish_activity(event)
                        elif isinstance(event, TurnFinished):
                            await markdown.update(event.reply)
                            self._post_files_note(event.created_files)
                            log_event(
                                "agent_turn_end", model=self._entry.id, outcome="finished"
                            )
                        elif isinstance(event, TurnFailed):
                            self._abandon_activity("cancelled")
                            self._render_error_block(
                                event.code, event.message, event.next_steps
                            )
                            self._post_files_note(event.created_files)
                            log_event(
                                "agent_turn_end",
                                model=self._entry.id,
                                outcome="failed",
                                code=event.code,
                            )
                        elif isinstance(event, TurnCancelled):
                            self._abandon_activity("cancelled")
                            self._post_line("turn cancelled.", "note")
                            self._post_files_note(event.created_files)
                            log_event(
                                "agent_turn_end",
                                model=self._entry.id,
                                outcome="cancelled",
                            )
                except Exception:  # noqa: BLE001 - the TUI must survive a broken turn
                    self._abandon_activity("cancelled")
                    self._render_error_block(
                        "model_request_failed",
                        "The turn failed unexpectedly.",
                        ("Retry the task; if it persists, switch models.",),
                    )
                    log_event(
                        "agent_turn_end",
                        model=self._entry.id,
                        outcome="failed",
                        code="model_request_failed",
                    )
            finally:
                self._turn_running = False
                self._input.read_only = False
                self._select.disabled = False
                self._abandon_activity("cancelled")

        # ---- model switching -----------------------------------------------------

        def on_select_changed(self, event: Select.Changed) -> None:
            if event.select is not self._select:
                return
            new_id = event.value
            if new_id == self._entry.id or self._switching:
                return
            if self._turn_running:
                self._post_line(
                    "Finish or cancel the current turn before switching models.", "note"
                )
                self._revert_select()
                return
            entry = next(
                (candidate for candidate in self._entries if candidate.id == new_id), None
            )
            if entry is None:
                self._revert_select()
                return
            try:
                session = self._session_factory(entry, self._tools)
            except SnowError as err:
                self._post_line(
                    f"Switch to {new_id} failed ({err.code});"
                    f" keeping {self._entry.id}.",
                    "error",
                )
                self._revert_select()
                return
            except Exception:  # noqa: BLE001 - a broken switch keeps the session
                self._post_line(
                    f"Switch to {new_id} failed; keeping {self._entry.id}.", "error"
                )
                self._revert_select()
                return
            self._entry = entry
            self._session = session
            self._conversation.remove_children()
            self._activity.clear()
            self._update_header()
            self._post_line(f"Switched to {entry.id}; new conversation started.", "note")

        def _revert_select(self) -> None:
            self._switching = True
            self._select.value = self._entry.id
            self._switching = False

        def _update_header(self) -> None:
            self.query_one("#header", Static).update(self.header_text())

    class SetupNoticeApp(App[None]):
        """First-run notice shown when no model configuration exists."""

        CSS = """
        #setup {
            padding: 1 2;
        }
        """

        BINDINGS = [
            Binding("ctrl+c", "quit", "Quit"),
            Binding("q", "quit", "Quit"),
            Binding("escape", "quit", "Quit"),
        ]

        def __init__(self, lines: list[str]) -> None:
            super().__init__()
            self._lines = lines

        def compose(self) -> ComposeResult:
            yield Static("\n".join(self._lines), id="setup", markup=False)

    globals()["AgentTuiApp"] = AgentTuiApp
    globals()["SetupNoticeApp"] = SetupNoticeApp
    _APP_LOADED = True
