"""Interactive TUI agent entry point.

Invoking ``snow-agent`` with no arguments in an interactive terminal, or
``snow-agent agent chat``, launches this TUI. It drives the core
:class:`~snow_agent.core.agent_loop.AgentSession` directly: the conversation
streams the model's answer into a Markdown widget, shows tool activity lines,
and reports the files a turn created. One turn runs at a time; ctrl+j sends
the input, ctrl+c cancels a running turn (or quits when idle). Follow-up
turns reuse the same session; switching models - via the header select or
``/model`` - keeps the conversation history and continues the active session
on the new model. ``/model`` additionally picks a thinking intensity built
from the model's reasoning options. Unrecognised slash input is sent to the
model as regular text.

When no model configuration exists yet, the guided
:class:`ProviderSetupApp` runs first: it loads the models.dev provider
catalog, lets the user pick a provider (or a custom endpoint), confirm the
base URL and API key, fetches the provider's model list and saves it as a
``providers`` section in models.yaml; the chat then starts with the saved
configuration.

textual and the core agent modules are imported lazily - importing this
module (and therefore every CLI call that reads help) never loads them.
The textual ``App`` classes are defined on first access of
``AgentTuiApp`` / ``ProviderSetupApp`` through the module ``__getattr__``
below.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..core.errors import SnowError

#: Attributes materialised on first access by the module ``__getattr__``.
_LAZY_APP_ATTRS = ("AgentTuiApp", "ProviderSetupApp")

#: Slug shape a custom provider id must fit (mirrors the parser rule).
_PROVIDER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def __getattr__(name: str) -> Any:
    if name in _LAZY_APP_ATTRS:
        _load_app_classes()
        return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _app_class(name: str) -> Any:
    """The lazily defined App class; textual is imported on first call."""
    _load_app_classes()
    return globals()[name]


def _default_session_factory(entry: Any, tools: Any, thinking: Any = None) -> Any:
    """Build the real AgentSession; tests inject their own factory instead."""
    from ..core.agent_loop import AgentSession

    return AgentSession(entry, tools, thinking=thinking)


def _default_catalog_loader() -> Any:
    """Load the provider catalog; runs inside a thread worker."""
    from ..core.provider_catalog import load_catalog

    return load_catalog()


async def _default_model_lister(**kwargs: Any) -> Any:
    """Discover a provider's models; runs inside an async worker."""
    from ..core.provider_models import discover_models

    return await discover_models(**kwargs)


def _default_provider_saver(
    config_path: Path, provider: dict[str, Any], *, default_model: str | None = None
) -> Path:
    """Persist one provider section; runs inside a thread worker."""
    from ..core.agent_models import save_provider

    return save_provider(config_path, provider, default_model=default_model)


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
        if err.code in ("model_config_missing", "model_config_empty"):
            saved_path = _run_provider_setup(err)
            if saved_path is None:
                return 0
            try:
                config = load_models_config(saved_path)
                entry = select_model(config, model_id)
            except SnowError as reload_err:
                _print_structured_error(reload_err)
                return 1
        else:
            _print_structured_error(err)
            return 1
    workspace = Path(cwd) if cwd is not None else Path(os.getcwd())
    from ..core.agent_tools import WorkspaceTools

    try:
        # Every configured key file is protected for the whole session, so a
        # later model switch cannot expose another entry's key material.
        # Inline provider keys live inside models.yaml itself, so those
        # entries point at the document and protect it too.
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


def _run_provider_setup(err: SnowError) -> Path | None:
    """Run the guided provider setup; returns the saved config path.

    ``None`` means the user quit without saving (exit code 0, like the
    former static setup notice).
    """
    raw = err.details.get("config_path")
    if not isinstance(raw, str) or not raw:
        _print_structured_error(err)
        return None
    app = _app_class("ProviderSetupApp")(config_path=Path(raw))
    app.run()
    result = getattr(app, "result", None)
    return result if isinstance(result, Path) else None


def _load_app_classes() -> None:
    """Define the textual App classes once, on first use (imports textual)."""
    global _APP_LOADED
    if globals().get("_APP_LOADED"):
        return
    import selectors
    from codecs import getincrementaldecoder
    from textual import work
    from textual._loop import loop_last
    from textual._parser import ParseError
    from textual._xterm_parser import XTermParser
    from textual.app import App, ComposeResult
    from textual.binding import Binding
    from textual.containers import Vertical, VerticalScroll
    from textual.drivers.linux_driver import LinuxDriver
    from textual.screen import ModalScreen
    from textual.widgets import (
        Button,
        Footer,
        Input,
        Markdown,
        OptionList,
        Select,
        Static,
        TextArea,
    )
    from textual.widgets.option_list import Option

    class EofAwareLinuxDriver(LinuxDriver):
        """Linux input loop that exits the app when the terminal disconnects.

        Upstream treats an empty stdin read as "no data this turn" and keeps
        polling: once the pseudo-terminal master is closed (or stdin reaches
        EOF), ``select`` reports the descriptor readable forever while every
        read returns ``b""``, so the input thread spins at 100% CPU and the
        app never exits. This override exits the app on the empty read or on
        a terminal read that fails with an I/O error.
        """

        def run_input_thread(self) -> None:
            selector = selectors.SelectSelector()
            selector.register(self.fileno, selectors.EVENT_READ)
            fileno = self.fileno
            EVENT_READ = selectors.EVENT_READ
            parser = XTermParser(self._debug)
            feed = parser.feed
            tick = parser.tick
            decode = getincrementaldecoder("utf-8")().decode
            read = os.read

            def exit_on_input_end() -> None:
                self.exit_event.set()
                try:
                    self._app.exit()
                except Exception:  # noqa: BLE001 - teardown races are harmless
                    pass

            def process_selector_events(selector_events, final=False):
                for last, (_key, mask) in loop_last(selector_events):
                    if mask & EVENT_READ:
                        try:
                            chunk = read(fileno, 1024 * 4)
                        except OSError:
                            if not final:
                                exit_on_input_end()
                            return
                        unicode_data = decode(chunk, final=final and last)
                        if not unicode_data:
                            if not final:
                                exit_on_input_end()
                            break
                        for event in feed(unicode_data):
                            self.process_message(event)
                for event in tick():
                    self.process_message(event)

            try:
                while not self.exit_event.is_set():
                    process_selector_events(selector.select(0.1))
                selector.unregister(self.fileno)
                process_selector_events(selector.select(0.1), final=True)
            finally:
                selector.close()
                try:
                    for event in feed(""):
                        pass
                except (EOFError, ParseError):
                    pass

    class ModelPickerScreen(ModalScreen[str | None]):
        """Modal model selection, grouped by provider with separators."""

        CSS = """
        ModelPickerScreen {
            align: center middle;
        }
        #model-picker {
            width: 64;
            max-height: 70%;
            border: tall $panel;
            background: $surface;
            padding: 1 2;
        }
        #model-picker OptionList {
            height: auto;
            max-height: 16;
        }
        """

        BINDINGS = [
            Binding("escape", "cancel", "Cancel"),
            Binding("ctrl+c", "cancel", "Cancel"),
        ]

        def __init__(self, groups: list[tuple[str, tuple[Any, ...]]], current_id: str) -> None:
            super().__init__()
            self._groups = groups
            self._current_id = current_id

        def compose(self) -> ComposeResult:
            with Vertical(id="model-picker"):
                yield Static("Select a model (grouped by provider)", classes="picker-title")
                option_list = OptionList(id="model-picker-options")
                for label, entries in self._groups:
                    option_list.add_option(Option(f"── {label} ──", disabled=True))
                    for entry in entries:
                        marker = "  · " if entry.id == self._current_id else ""
                        option_list.add_option(Option(f"{marker}{entry.id}", id=entry.id))
                yield option_list

        def on_mount(self) -> None:
            self.call_after_refresh(self.query_one("#model-picker-options", OptionList).focus)

        def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
            if event.option.id:
                self.dismiss(event.option.id)

        def action_cancel(self) -> None:
            self.dismiss(None)

    class ThinkingPickerScreen(ModalScreen[Any]):
        """Modal thinking-intensity selection for one model."""

        CSS = """
        ThinkingPickerScreen {
            align: center middle;
        }
        #thinking-picker {
            width: 56;
            height: auto;
            border: tall $panel;
            background: $surface;
            padding: 1 2;
        }
        #thinking-picker OptionList {
            height: auto;
            max-height: 12;
        }
        """

        BINDINGS = [
            Binding("escape", "cancel", "Cancel"),
            Binding("ctrl+c", "cancel", "Cancel"),
        ]

        def __init__(self, model_id: str, choices: list[Any]) -> None:
            super().__init__()
            self._model_id = model_id
            self._choices = choices

        def compose(self) -> ComposeResult:
            with Vertical(id="thinking-picker"):
                yield Static(
                    f"Thinking intensity for {self._model_id}", classes="picker-title"
                )
                option_list = OptionList(id="thinking-picker-options")
                option_list.add_option(Option("provider default", id=""))
                for index, choice in enumerate(self._choices):
                    option_list.add_option(Option(choice.label, id=str(index)))
                yield option_list

        def on_mount(self) -> None:
            self.call_after_refresh(
                self.query_one("#thinking-picker-options", OptionList).focus
            )

        def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
            option_id = event.option.id
            if option_id is None or option_id == "":
                self.dismiss(None)
                return
            try:
                self.dismiss(self._choices[int(option_id)])
            except (IndexError, ValueError):
                self.dismiss(None)

        def action_cancel(self) -> None:
            self.dismiss(None)

    class AgentTuiApp(App[None]):
        """Interactive conversation with the built-in agent loop."""

        def get_driver_class(self) -> type:
            # Exit cleanly at end of input instead of spinning on a dead
            # descriptor (pseudo-terminal closed or stdin EOF).
            if sys.platform == "win32":
                return super().get_driver_class()
            return EofAwareLinuxDriver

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
            thinking: Any = None,
        ) -> None:
            super().__init__()
            self._entries = tuple(entries)
            self._entry = entry
            self._tools = tools
            self._workspace = workspace
            self._session_factory = session_factory
            self._thinking = thinking
            self._session = session_factory(entry, tools, thinking)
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
        def current_thinking(self) -> Any:
            """The thinking intensity applied to the active session."""
            return self._thinking

        @property
        def session(self) -> Any:
            """The active conversation session."""
            return self._session

        def header_text(self) -> str:
            entry = self._entry
            text = (
                f"model: {entry.id}   provider: {entry.display_provider}   "
                f"protocol: {entry.protocol}"
            )
            if self._thinking is not None:
                text += f"   thinking: {self._thinking.label}"
            text += f"   workspace: {self._workspace}"
            return text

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
            if text.startswith("/"):
                command, _, argument = text.partition(" ")
                if command == "/model":
                    self._input.text = ""
                    self._open_model_picker(argument.strip() or None)
                    return
                if command == "/help":
                    self._input.text = ""
                    self._post_slash_help()
                    return
                # Unrecognised slash input falls through as regular text.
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

        def _post_slash_help(self) -> None:
            lines = [
                "slash commands:",
                "  /model [ID]   pick a model (grouped by provider) and its thinking"
                " intensity",
                "  /help         show this help",
                "anything else starting with '/' is sent to the model as regular text.",
            ]
            self._post_line("\n".join(lines), "note")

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
            self._switch_entry(entry, None)

        def _open_model_picker(self, argument: str | None) -> None:
            """Open the grouped model picker (or switch directly by id)."""
            if self._turn_running:
                self._post_line(
                    "Finish or cancel the current turn before switching models.", "note"
                )
                return
            if argument:
                entry = next(
                    (candidate for candidate in self._entries if candidate.id == argument),
                    None,
                )
                if entry is None:
                    self._post_line(
                        f"/model: no model id {argument!r}; open /model without"
                        " arguments to pick from the list.",
                        "error",
                    )
                    return
                self._switch_entry(entry, None)
                return
            self.push_screen(
                ModelPickerScreen(self._model_groups(), self._entry.id),
                self._model_picked,
            )

        def _model_groups(self) -> list[tuple[str, tuple[Any, ...]]]:
            from ..core.agent_models import group_by_provider

            return group_by_provider(self._entries)

        def _model_picked(self, entry_id: str | None) -> None:
            if not entry_id:
                return
            entry = next(
                (candidate for candidate in self._entries if candidate.id == entry_id), None
            )
            if entry is None:
                return
            from ..core.agent_models import thinking_choices

            choices = thinking_choices(entry)
            if not choices:
                self._switch_entry(entry, None)
                return
            self.push_screen(
                ThinkingPickerScreen(entry.id, choices),
                lambda choice: self._switch_entry(entry, choice),
            )

        def _switch_entry(self, entry: Any, thinking: Any) -> None:
            """Switch the active session to ``entry`` with ``thinking``, keeping history."""
            if entry.id == self._entry.id and thinking == self._thinking:
                return
            try:
                switch = getattr(self._session, "switch_model", None)
                if callable(switch):
                    switch(entry, thinking=thinking)
                    session = self._session
                else:
                    session = self._session_factory(entry, self._tools, thinking)
            except SnowError as err:
                self._post_line(
                    f"Switch to {entry.id} failed ({err.code});"
                    f" keeping {self._entry.id}.",
                    "error",
                )
                self._revert_select()
                return
            except Exception:  # noqa: BLE001 - a broken switch keeps the session
                self._post_line(
                    f"Switch to {entry.id} failed; keeping {self._entry.id}.", "error"
                )
                self._revert_select()
                return
            self._entry = entry
            self._thinking = thinking
            self._session = session
            self._activity.clear()
            self._revert_select()
            self._update_header()
            note = f"Switched to {entry.id}."
            if thinking is not None:
                note = f"Switched to {entry.id} ({thinking.label})."
            self._post_line(note, "note")

        def _revert_select(self) -> None:
            self._switching = True
            self._select.value = self._entry.id
            self._switching = False

        def _update_header(self) -> None:
            self.query_one("#header", Static).update(self.header_text())

    class ProviderSetupApp(App[None]):
        """Guided first-run provider setup: provider → credentials → models.

        The provider list and the per-model reasoning metadata come from
        the models.dev catalog (loaded through ``catalog_loader``); the
        model ids come from the provider's own listing endpoint (through
        ``model_lister``), with the catalog as fallback. The result is
        saved as one ``providers`` section of models.yaml via ``saver``.
        Every collaborator is injectable so the whole flow tests headless.
        """

        def get_driver_class(self) -> type:
            # Same end-of-input exit as the chat screen.
            if sys.platform == "win32":
                return super().get_driver_class()
            return EofAwareLinuxDriver

        CSS = """
        #setup {
            padding: 1 2;
            height: 1fr;
            overflow-y: auto;
        }
        .stage-title {
            color: $accent;
        }
        .hint {
            color: $text-muted;
            margin-top: 1;
        }
        .status {
            color: $secondary;
            margin-top: 1;
        }
        ProviderSetupApp Input {
            margin-top: 1;
        }
        ProviderSetupApp OptionList {
            height: auto;
            max-height: 12;
            margin-top: 1;
        }
        ProviderSetupApp Button {
            margin-top: 1;
            margin-right: 1;
        }
        """

        BINDINGS = [
            Binding("ctrl+c", "quit_setup", "Quit without saving"),
        ]

        def __init__(
            self,
            *,
            config_path: Path,
            catalog_loader: Callable[[], Any] = _default_catalog_loader,
            model_lister: Callable[..., Any] = _default_model_lister,
            saver: Callable[..., Any] = _default_provider_saver,
        ) -> None:
            super().__init__()
            self._config_path = config_path
            self._catalog_loader = catalog_loader
            self._model_lister = model_lister
            self._saver = saver
            self._catalog: Any = None
            self._providers: list[Any] = []
            self._provider: Any = None  # catalog provider, or None for custom
            self._discovered: list[Any] = []
            self._chosen_model: str | None = None
            self._pending: dict[str, str] | None = None
            #: The saved models.yaml path after a successful save.
            self.result: Path | None = None

        def compose(self) -> ComposeResult:
            with Vertical(id="setup"):
                yield Static(
                    "Welcome to the snow-agent assistant.", classes="stage-title"
                )
                yield Static(
                    f"Model configuration will be saved to {self._config_path}.",
                    classes="hint",
                )
                yield Vertical(id="setup-body")
            yield Footer()

        def on_mount(self) -> None:
            # markup=False: status lines carry error codes in [brackets] that
            # Rich markup would otherwise swallow as style tags.
            self._body.mount(
                Static(
                    "Loading the provider catalog (models.dev)…",
                    id="catalog-status",
                    markup=False,
                )
            )
            self._catalog_worker()

        @property
        def _body(self) -> Vertical:
            return self.query_one("#setup-body", Vertical)

        def _status_line(self, err: SnowError) -> str:
            steps = " ".join(err.next_steps or ())
            return f"error[{err.code}]: {err.message}\n  next: {steps}"

        # ---- catalog stage --------------------------------------------------

        @work(thread=True, exclusive=True, group="catalog")
        def _catalog_worker(self) -> None:
            try:
                catalog = self._catalog_loader()
            except SnowError as err:
                self.call_from_thread(self._catalog_failed, err)
                return
            except Exception:  # noqa: BLE001 - any loader break is a setup failure
                self.call_from_thread(
                    self._catalog_failed,
                    SnowError(
                        "provider_catalog_unavailable",
                        "The provider catalog could not be loaded.",
                        next_steps=("Retry, or configure models.yaml manually.",),
                    ),
                )
                return
            self.call_from_thread(self._catalog_loaded, catalog)

        def _catalog_loaded(self, catalog: Any) -> None:
            self._catalog = catalog
            self._providers = catalog.providers()
            self._show_providers()

        def _catalog_failed(self, err: SnowError) -> None:
            body = self._body
            status = body.query_one("#catalog-status", Static)
            status.update(self._status_line(err))
            body.mount(Button("Retry", id="retry-catalog"))

        def _show_providers(self) -> None:
            body = self._body
            body.remove_children()
            body.mount(Static("Pick a model provider", classes="stage-title"))
            body.mount(
                Static(
                    "The list comes from the models.dev catalog; type to filter."
                    " Pick 'Custom endpoint' for self-hosted vLLM, Ollama and"
                    " other OpenAI-compatible services.",
                    classes="hint",
                )
            )
            body.mount(Input(placeholder="filter providers…", id="provider-filter"))
            option_list = OptionList(id="provider-list")
            self._add_provider_options(option_list, "")
            body.mount(option_list)
            self.call_after_refresh(option_list.focus)

        def _add_provider_options(self, option_list: OptionList, query: str) -> None:
            option_list.add_option(
                Option("Custom endpoint (self-hosted vLLM, Ollama, …)", id="__custom__")
            )
            needle = query.strip().lower()
            shown = 0
            for provider in self._providers:
                if shown >= 300:
                    break
                label = f"{provider.name} ({provider.id})"
                if needle and needle not in label.lower():
                    continue
                option_list.add_option(Option(label, id=provider.id))
                shown += 1

        # ---- credentials stage ------------------------------------------------

        def _show_credentials(self) -> None:
            body = self._body
            body.remove_children()
            custom = self._provider is None
            if custom:
                body.mount(Static("Custom endpoint", classes="stage-title"))
                body.mount(
                    Static(
                        "Choose a provider id (slug) and the protocol; the model"
                        " list is fetched from your endpoint.",
                        classes="hint",
                    )
                )
                body.mount(Input(placeholder="provider id, e.g. my-vllm", id="custom-id"))
                body.mount(
                    Select(
                        [("openai", "openai"), ("anthropic", "anthropic")],
                        value="openai",
                        allow_blank=False,
                        id="custom-protocol",
                    )
                )
                base_prefill = ""
            else:
                provider = self._provider
                body.mount(
                    Static(f"Provider: {provider.name} ({provider.id})", classes="stage-title")
                )
                body.mount(Static(f"protocol: {provider.protocol}", classes="hint"))
                if provider.env_var:
                    body.mount(
                        Static(
                            f"The provider documents the key environment variable"
                            f" {provider.env_var}.",
                            classes="hint",
                        )
                    )
                base_prefill = provider.api_base
            body.mount(Input(value=base_prefill, placeholder="https://…/v1", id="base-url"))
            body.mount(Input(password=True, placeholder="API key", id="api-key"))
            body.mount(Button("Fetch models", id="fetch-models", variant="primary"))
            body.mount(Button("Back", id="back-providers"))
            body.mount(Static("", id="cred-status", classes="status", markup=False))
            self.call_after_refresh(self.query_one("#base-url", Input).focus)

        # ---- model stage ------------------------------------------------------

        def _show_models(self, models: list[Any]) -> None:
            body = self._body
            body.remove_children()
            source = models[0].source if models else "endpoint"
            body.mount(Static(f"{len(models)} models ({source})", classes="stage-title"))
            if source == "catalog":
                body.mount(
                    Static(
                        "The endpoint exposes no listing route or could not be"
                        " reached; the catalog model list is shown instead.",
                        classes="hint",
                    )
                )
            option_list = OptionList(id="model-list")
            for model in models:
                label = model.id + ("  · thinking" if model.reasoning else "")
                option_list.add_option(Option(label, id=model.id))
            body.mount(option_list)
            body.mount(
                Button(
                    "Save and start chatting", id="save-provider", variant="primary",
                    disabled=True,
                )
            )
            body.mount(Button("Back", id="back-credentials"))
            body.mount(Static("", id="save-status", classes="status", markup=False))
            self.call_after_refresh(option_list.focus)

        # ---- widget events ------------------------------------------------------

        def on_input_changed(self, event: Input.Changed) -> None:
            if event.input.id != "provider-filter":
                return
            option_list = self.query_one("#provider-list", OptionList)
            option_list.clear_options()
            self._add_provider_options(option_list, event.value)

        def on_input_submitted(self, event: Input.Submitted) -> None:
            if event.input.id in ("base-url", "api-key"):
                self._start_fetch()

        def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
            if event.option_list.id == "provider-list":
                option_id = event.option.id
                if option_id == "__custom__":
                    self._provider = None
                else:
                    self._provider = next(
                        (item for item in self._providers if item.id == option_id), None
                    )
                self._show_credentials()
            elif event.option_list.id == "model-list" and event.option.id:
                self._chosen_model = event.option.id
                try:
                    save_button = self.query_one("#save-provider", Button)
                except Exception:  # noqa: BLE001 - stage not mounted yet
                    return
                save_button.disabled = False

        def on_button_pressed(self, event: Button.Pressed) -> None:
            if event.button.id == "retry-catalog":
                status = self._body.query_one("#catalog-status", Static)
                status.update("Loading the provider catalog (models.dev)…")
                self._catalog_worker()
            elif event.button.id == "fetch-models":
                self._start_fetch()
            elif event.button.id == "back-providers":
                self._show_providers()
            elif event.button.id == "back-credentials":
                self._show_credentials()
            elif event.button.id == "save-provider":
                self._save()

        def action_quit_setup(self) -> None:
            self.exit()

        # ---- flow helpers -------------------------------------------------------

        def _input_value(self, widget_id: str) -> str:
            try:
                return self.query_one(f"#{widget_id}", Input).value.strip()
            except Exception:  # noqa: BLE001 - stage not mounted
                return ""

        def _current_protocol(self) -> str:
            if self._provider is not None:
                return self._provider.protocol
            try:
                return str(self.query_one("#custom-protocol", Select).value)
            except Exception:  # noqa: BLE001 - stage not mounted
                return "openai"

        def _current_provider_id(self) -> str:
            if self._provider is not None:
                return self._provider.id
            return self._input_value("custom-id")

        def _start_fetch(self) -> None:
            status = self._body.query_one("#cred-status", Static)
            provider_id = self._current_provider_id()
            base_url = self._input_value("base-url")
            api_key = self._input_value("api-key")
            if self._provider is None and (
                not provider_id or _PROVIDER_ID_RE.match(provider_id) is None
            ):
                status.update(
                    "error[invalid_provider_id]: the provider id must be a short slug"
                    " (letters, digits, '.', '_' or '-')."
                )
                return
            if not base_url.startswith(("http://", "https://")) or not api_key:
                status.update("Fill in the base URL and the API key, then fetch again.")
                return
            # Credentials are captured here: the model stage below removes the
            # input widgets, and saving must not depend on destroyed controls.
            self._pending = {
                "provider_id": provider_id,
                "protocol": self._current_protocol(),
                "base_url": base_url,
                "api_key": api_key,
            }
            self._fetch_models_worker()

        @work(exclusive=True, group="models")
        async def _fetch_models_worker(self) -> None:
            status = self._body.query_one("#cred-status", Static)
            pending = self._pending
            catalog_models: list[Any] = []
            if self._provider is not None:
                catalog_models = list(self._catalog.models_for(self._provider.id))
            status.update("Fetching models from the provider…")
            try:
                models = await self._model_lister(
                    protocol=pending["protocol"],
                    base_url=pending["base_url"],
                    api_key=pending["api_key"],
                    catalog_models=catalog_models,
                )
            except SnowError as err:
                status.update(self._status_line(err))
                return
            except Exception:  # noqa: BLE001 - the wizard must survive any fetch error
                status.update(
                    "error[model_request_failed]: the fetch failed unexpectedly;"
                    " check the base URL and key, then retry."
                )
                return
            if not models:
                status.update(
                    "error[model_list_empty]: the endpoint returned no models;"
                    " check the base URL and key, then retry."
                )
                return
            self._discovered = list(models)
            self._chosen_model = None
            self._show_models(self._discovered)

        def _save(self) -> None:
            if not self._chosen_model or not self._discovered or not self._pending:
                return
            pending = self._pending
            provider_id = pending["provider_id"]
            provider: dict[str, Any] = {
                "id": provider_id,
                "protocol": pending["protocol"],
                "base_url": pending["base_url"],
                "api_key": pending["api_key"],
            }
            if self._provider is not None and self._provider.name != provider_id:
                provider["name"] = self._provider.name
            provider["models"] = [
                {
                    "id": model.id,
                    **({"name": model.name} if model.name else {}),
                    "reasoning": bool(model.reasoning),
                    **(
                        {"reasoning_options": [dict(option) for option in model.reasoning_options]}
                        if model.reasoning_options
                        else {}
                    ),
                }
                for model in self._discovered
            ]
            default_model = f"{provider_id}/{self._chosen_model}"
            self._save_worker(provider, default_model)

        @work(thread=True, exclusive=True, group="save")
        def _save_worker(self, provider: dict[str, Any], default_model: str) -> None:
            try:
                path = self._saver(self._config_path, provider, default_model=default_model)
            except SnowError as err:
                self.call_from_thread(
                    self._save_failed, self._status_line(err)
                )
                return
            except Exception:  # noqa: BLE001 - surface as a retryable save failure
                self.call_from_thread(
                    self._save_failed,
                    "error[model_config_invalid]: saving failed unexpectedly; retry"
                    " or configure models.yaml manually.",
                )
                return
            self.call_from_thread(self._saved, path)

        def _save_failed(self, message: str) -> None:
            try:
                self.query_one("#save-status", Static).update(message)
            except Exception:  # noqa: BLE001 - stage not mounted
                pass

        def _saved(self, path: Path) -> None:
            self.result = path
            self.exit()

    globals()["AgentTuiApp"] = AgentTuiApp
    globals()["ProviderSetupApp"] = ProviderSetupApp
    _APP_LOADED = True
