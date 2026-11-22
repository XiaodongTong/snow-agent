"""Interactive TUI agent entry point.

Invoking ``snow-agent`` with no arguments in an interactive terminal, or
``snow-agent agent chat``, launches this TUI. It drives the core
:class:`~snow_agent.core.agent_loop.AgentSession` directly: each user turn
mounts a turn block that grows in true event order - the model's reasoning
streams into a muted thinking block, answer text into Markdown blocks, tool
calls appear as compact single-line activities that expand (click, or focus
plus enter/space) into input-argument and result summaries, and the final
answer plus the created-files note close the turn. Finished turns can be
collapsed to a summary line (ctrl+o, or click the summary) and the session
has a final-result-only view (ctrl+t or ``/view``) that hides all process
blocks while errors always stay visible.

Key contract (aligned with Claude Code / Codex CLI habits): enter sends the
draft, shift+enter (and alt+enter when the terminal reports it) inserts a
newline, ``\\`` + enter continues the line; ctrl+c stops a running turn (pausing
any follow-up queue) or clears an idle draft and opens a 2-second confirmation
window so a second ctrl+c quits immediately (consistent across chat, modals and
the first-run wizard); esc closes menus, modals and steps back in the wizard
when a previous step exists (never stops a chat turn); ctrl+d quits when the
draft is empty and idle; ``/exit`` and ``/quit`` quit explicitly. While a turn
runs the input stays editable and enter queues follow-up messages that run in
FIFO order; up recalls queued or earlier drafts, ctrl+r searches this session's
input history. A ``/`` at the start of the draft opens a command menu
(``/help`` ``/model`` ``/connect`` ``/view`` ``/clear`` ``/exit`` ``/quit``);
unknown commands stay local with a hint, and a draft starting with ``\\`` is
sent literally. ``/model`` opens a searchable grouped picker where up/down
move the highlight while focus stays in the search input; only the final
confirmation applies a model or thinking-intensity change and every stage can
be cancelled without side effects. The conversation follows the bottom while
the user is there; pageup/pagedown read back and ctrl+end returns, without
moving the draft.

When no model configuration exists yet, the guided
:class:`ProviderSetupApp` runs first: it loads the models.dev provider
catalog, lets the user pick a provider by typing to filter and navigating with
up/down directly from the search box (or a custom endpoint), walks through
single-input Base URL and masked API key steps, fetches the provider's model
list and saves immediately when a model is selected (Enter or click) as a
``providers`` section in models.yaml; the chat then starts with the saved
configuration. Form drafts survive going back and forth within one wizard run.
The same flow runs inside an existing chat via ``/connect``
(:class:`ProviderSetupScreen`): saving merges the new provider into the
models.yaml the session loaded, refreshes the ``/model`` list and protects
the config file and any new key paths for the rest of the session, while the
current model and conversation stay untouched until the user switches.

textual and the core agent modules are imported lazily - importing this
module (and therefore every CLI call that reads help) never loads them.
The textual ``App`` classes are defined on first access of
``AgentTuiApp`` / ``ProviderSetupApp`` / ``ProviderSetupScreen`` through
the module ``__getattr__`` below.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..core.errors import SnowError

#: Attributes materialised on first access by the module ``__getattr__``.
_LAZY_APP_ATTRS = (
    "AgentTuiApp",
    "ProviderSetupApp",
    "ProviderSetupScreen",
    "ImeAwareXTermParser",
)

#: Slug shape a custom provider id must fit (mirrors the parser rule).
_PROVIDER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

#: Chat slash commands. This table is the single source for the command
#: menu candidates, ``/help`` and command dispatch.
CHAT_COMMANDS: tuple[dict[str, str], ...] = (
    {
        "name": "/help",
        "usage": "/help",
        "description": "show commands and key help",
    },
    {
        "name": "/model",
        "usage": "/model [ID]",
        "description": "pick a model (searchable) and its thinking intensity",
    },
    {
        "name": "/connect",
        "usage": "/connect",
        "description": "add another provider (guided wizard) and refresh the model list",
    },
    {
        "name": "/view",
        "usage": "/view",
        "description": "toggle the final-result-only view (ctrl+t)",
    },
    {
        "name": "/clear",
        "usage": "/clear",
        "description": "reset conversation and model context",
    },
    {
        "name": "/exit",
        "usage": "/exit",
        "description": "quit snow-agent",
    },
    {
        "name": "/quit",
        "usage": "/quit",
        "description": "quit snow-agent",
    },
)

#: Thinking-picker results: plain ``None`` cannot separate "confirmed the
#: provider default" from "cancelled the page", so the flow uses sentinels.
_THINKING_DEFAULT = object()
_THINKING_CANCEL = object()

#: Input height range in display rows: compact when empty, capped growth.
_INPUT_MIN_HEIGHT = 1
_INPUT_MAX_HEIGHT = 8
_INPUT_BORDER_ROWS = 2  # TextArea renders a default tall border, included in height

#: Fixed UTF-8 byte caps for one tool call's displayed arguments / result in
#: the expandable detail view; larger payloads are clipped with a marker.
TOOL_DETAIL_DISPLAY_BYTES = 4096
TOOL_RESULT_DISPLAY_BYTES = 4096

#: Marker appended by ``_clip_label`` when a display text was cut.
_TRUNCATED_MARKER = " …[truncated]"

#: Tool result keys rendered as a compact summary line (in this order).
_RESULT_SUMMARY_KEYS = ("path", "bytes", "start_line")

#: Unified double-Ctrl+C exit prompt and confirmation window (seconds).
_EXIT_CONFIRM_TEXT = "再按一次 Ctrl+C 退出"
_EXIT_WINDOW_SECONDS = 2.0

#: Kitty keyboard protocol push sequence matcher; overridden to flag 1
#: (disambiguate escape codes) so Shift+Enter/Esc stay distinct without
#: enabling REPORT_ALL_KEYS which interferes with terminal IME composition.
_KITTY_PUSH_RE = re.compile(r"^\x1b\[>\d+u$")
_KITTY_DISAMBIGUATE_SEQ = "\x1b[>1u"

#: Label and search keywords for the custom-endpoint wizard entry.
_CUSTOM_PROVIDER_LABEL = "Custom endpoint (self-hosted vLLM, Ollama, …)"
_CUSTOM_PROVIDER_KEYWORDS = (
    "custom",
    "endpoint",
    "self-hosted",
    "vllm",
    "ollama",
    "自定义",
)


def _filter_ime_burst_events(batch: list[Any]) -> list[Any]:
    """Suppress a leaked trailing Enter bundled in the same read as committed text.

    When a terminal / IME commits composition text and also leaks CR or
    ``CSI 13u`` in the same ``os.read()`` chunk (outside bracketed paste), the
    chunk parses to printable text ``Key`` events followed by a single trailing
    ``Key(key="enter")``. Dropping only that trailing ``enter`` preserves all
    committed characters without using character-range heuristics or arbitrary
    delays; a subsequent standalone Enter read submits immediately.
    """
    if len(batch) < 2:
        return batch
    last = batch[-1]
    if (
        getattr(last, "key", None) == "enter"
        and not getattr(last, "is_printable", False)
        and all(
            getattr(ev, "is_printable", False)
            and isinstance(getattr(ev, "character", None), str)
            for ev in batch[:-1]
        )
    ):
        return batch[:-1]
    return batch


def _clip_utf8(text: str, budget: int) -> str:
    """Cut ``text`` to at most ``budget`` UTF-8 bytes on a character boundary."""
    used = 0
    out: list[str] = []
    for char in text:
        width = len(char.encode("utf-8"))
        if used + width > budget:
            break
        out.append(char)
        used += width
    return "".join(out)


def _clip_label(text: str, limit: int) -> str:
    """Clip ``text`` to ``limit`` bytes, marking the cut for the detail view."""
    clipped = _clip_utf8(text, limit)
    if clipped != text:
        return clipped + _TRUNCATED_MARKER
    return clipped


def _tool_result_summary(envelope: dict[str, Any]) -> str:
    """One-line summary of a tool result envelope for the detail view.

    Successful envelopes summarize their ``data`` fields (paths / bytes /
    lines / matches plus ``truncated`` and ``note``); failures surface the
    error code and model-readable message verbatim.
    """
    if envelope.get("ok") is True:
        data = envelope.get("data")
        parts = ["ok"]
        if isinstance(data, dict):
            for key in _RESULT_SUMMARY_KEYS:
                if key in data:
                    parts.append(f"{key}={data[key]}")
            if isinstance(data.get("lines"), list):
                parts.append(f"lines={len(data['lines'])}")
                first = next(
                    (
                        item.get("text")
                        for item in data["lines"]
                        if isinstance(item, dict) and isinstance(item.get("text"), str)
                    ),
                    None,
                )
                if first:
                    parts.append("first: " + _clip_utf8(first, 80))
            if isinstance(data.get("paths"), list):
                parts.append(f"paths={len(data['paths'])}")
                if data["paths"]:
                    parts.append("first: " + _clip_utf8(str(data["paths"][0]), 80))
            if isinstance(data.get("matches"), list):
                parts.append(f"matches={len(data['matches'])}")
                first = data["matches"][0] if data["matches"] else None
                if isinstance(first, dict):
                    text = (
                        f"{first.get('path')}:{first.get('line')}"
                        f" {first.get('text', '')}"
                    )
                    parts.append("first: " + _clip_utf8(text, 80))
            if data.get("truncated"):
                parts.append("truncated")
            if data.get("note"):
                parts.append(f"note: {data['note']}")
        else:
            # A size-bounded envelope carries the clipped JSON text of data.
            text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
            parts.append(_clip_utf8(text, 256))
        if envelope.get("truncated"):
            parts.append("truncated")
        if envelope.get("note"):
            parts.append(f"note: {envelope['note']}")
        return " ".join(str(part) for part in parts)
    error = envelope.get("error")
    error = error if isinstance(error, dict) else {}
    code = str(error.get("code", "unknown"))
    message = str(error.get("message", ""))
    return f"error[{code}]: {message}"


def _tool_detail_text(entry: dict[str, Any]) -> str:
    """Render one tool call's expandable detail from its recorded data.

    Input arguments and the result summary are clipped independently at the
    module byte caps; the data comes from the loop's tool events (the result
    envelope exactly as the model received it), never from the workspace.
    """
    name = str(entry.get("name", ""))
    arguments = entry.get("arguments")
    raw_args = entry.get("raw_args")
    if isinstance(arguments, dict):
        try:
            args_text = json.dumps(arguments, ensure_ascii=False, indent=2)
        except (TypeError, ValueError):
            args_text = str(arguments)
        args_line = f"args: {args_text}"
    elif isinstance(raw_args, str) and raw_args:
        args_line = f"args (invalid JSON): {raw_args}"
    else:
        args_line = "args: (unavailable)"
    lines = [f"tool: {name}", _clip_label(args_line, TOOL_DETAIL_DISPLAY_BYTES)]
    envelope = entry.get("envelope")
    if isinstance(envelope, dict):
        summary = _tool_result_summary(envelope)
    elif entry.get("finished"):
        summary = "(no result reported)"
    else:
        summary = "(running…)"
    lines.append(_clip_label(f"result: {summary}", TOOL_RESULT_DISPLAY_BYTES))
    return "\n".join(lines)


class _TurnState:
    """Per-user-turn conversation state: widgets, counters and outcome.

    The app creates one instance per started turn; widget references are the
    lazily-defined textual classes and stay ``None`` until mounted. Process
    visibility (collapse / final-only view) is applied by the app, never
    here, so the state stays a plain data holder.
    """

    def __init__(self) -> None:
        self.container: Any = None  # the turn Vertical in the conversation
        self.markdown: Any = None  # answer Markdown of the current request
        self.text_parts: list[str] = []
        self.thinking: Any = None  # reasoning Static of the current request
        self.thinking_parts: list[str] = []
        self.activities: dict[str, dict[str, Any]] = {}
        self.tool_total = 0
        self.tool_ok = 0
        self.tool_failed = 0
        self.final_reply: str | None = None
        self.terminal: str | None = None  # "failed" / "cancelled" when no reply
        self.terminal_code: str | None = None
        self.collapsed = False
        self.summary: Any = None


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


def _default_models_path() -> Path:
    """The models.yaml location when no ``--config`` path was given.

    Same resolution rules as ``load_models_config(None)``: the
    ``SNOW_AGENT_CONFIG_DIR`` directory when set, otherwise ``~/.snow-agent``.
    """
    from ..core.agent_models import MODELS_FILENAME
    from ..core.config import ConfigStore

    return ConfigStore().base_dir / MODELS_FILENAME


def _setup_flow_css(host: str) -> str:
    """The guided-setup stylesheet, scoped to one host class.

    Both hosts mount the same widget ids; only the type-scoped rules need
    the host's class name, and keeping them scoped stops the styles from
    leaking into the surrounding chat widgets when the flow is hosted as a
    modal screen.
    """
    return f"""
    #setup {{
        padding: 1 2;
        height: 1fr;
        overflow-y: auto;
    }}
    .stage-title {{
        color: $accent;
    }}
    .hint {{
        color: $text-muted;
        margin-top: 1;
    }}
    .status {{
        color: $secondary;
        margin-top: 1;
    }}
    #provider-status {{
        color: $text-muted;
        margin-top: 1;
    }}
    #setup-exit-status {{
        height: 1;
        padding: 0 2;
        color: $warning;
        display: none;
    }}
    {host} Input {{
        margin-top: 1;
    }}
    {host} OptionList {{
        height: auto;
        max-height: 12;
        margin-top: 1;
    }}
    {host} OptionList > .option-list--option-highlighted {{
        color: $block-cursor-foreground;
        background: $block-cursor-background;
        text-style: $block-cursor-text-style;
    }}
    {host} Button {{
        margin-top: 1;
        margin-right: 1;
    }}
    """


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
    workspace = (Path(cwd) if cwd is not None else Path(os.getcwd())).resolve()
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
        workspace=tools.root,
        session_factory=_default_session_factory,
        config_path=config.config_path,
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

    from textual import events, work
    from textual._keyboard_protocol import FUNCTIONAL_KEYS, MODIFIER_FUNCTIONAL_KEYS
    from textual._loop import loop_last
    from textual._parser import ParseError
    from textual._xterm_parser import (
        SPECIAL_KEY_TO_CHARACTER,
        XTermParser,
        _re_extended_key,
    )
    from textual.app import App, ComposeResult
    from textual.binding import Binding
    from textual.containers import Vertical, VerticalScroll
    from textual.drivers.linux_driver import LinuxDriver
    from textual.keys import KEY_NAME_REPLACEMENTS, Keys, _character_to_key
    from textual.screen import ModalScreen, Screen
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

    class ImeAwareXTermParser(XTermParser):
        """XTerm/Kitty parser that preserves IME text and modifyOtherKeys Enter.

        Fixes three terminal-input hazards in upstream ``XTermParser``:
        1. Kitty ``CSI 13;...;<codepoints>u`` (Enter carrying associated
           printable IME text) emits text characters instead of ``enter``.
        2. Kitty key-release events (``:<event_type>`` == ``3``) emit
           ``Keys.Ignore`` instead of raising ``ValueError``.
        3. XTerm ``modifyOtherKeys`` sequences for Enter (``CSI 27;<mod>;13~``)
           normalize to ``shift+enter`` / ``alt+enter`` / ``ctrl+enter``.
        """

        def _parse_extended_key(self, sequence: str) -> list[events.Key] | None:
            if (match := _re_extended_key.fullmatch(sequence)) is None:
                return None

            codes, end = match.groups(default="")
            codepoint_str, modifiers_str, text_str, *_ = codes.split(";") + ["", "", ""]

            codepoint_part = codepoint_str.partition(":")[0]
            mod_part, _, event_type = modifiers_str.partition(":")
            if event_type == "3":
                # Kitty key-release event: consume cleanly without firing actions.
                return [events.Key(Keys.Ignore, sequence)]

            try:
                codepoint = int(codepoint_part or "1")
                modifiers = int(mod_part or "0")
            except ValueError:
                return None

            # Normalize XTerm modifyOtherKeys: CSI 27;<mod>;<key>~
            if end == "~" and codepoint == 27 and text_str.isdecimal():
                mapped_cp = int(text_str)
                if mapped_cp in (9, 13, 27, 127):
                    codepoint = mapped_cp
                    end = "u"
                    text_str = ""

            key_events: list[events.Key] = []
            functional = FUNCTIONAL_KEYS.get(f"{codepoint}{end}", "")

            for text in self._parse_colon_codepoints(text_str):
                if (
                    functional
                    and text is not None
                    and text.isprintable()
                    and text not in ("\r", "\n", "\t")
                ):
                    name = _character_to_key(text) if not text.isalnum() else text
                    name = KEY_NAME_REPLACEMENTS.get(name, name)
                    key_events.append(events.Key(name, text))
                    continue

                if not (key := functional):
                    key = _character_to_key(text if text else chr(codepoint))

                key_tokens: list[str] = []
                if (
                    modifiers
                    and key not in MODIFIER_FUNCTIONAL_KEYS
                    and text_str is not None
                ):
                    modifier_bits = modifiers - 1
                    mod_names = ("alt", "ctrl", "super", "hyper", "meta")
                    if modifier_bits & 1 and (text is None or text.isspace()):
                        key_tokens.append("shift")
                    for bit, modifier in enumerate(mod_names, 1):
                        if modifier == "alt" and text is not None:
                            continue
                        if modifier_bits & (1 << bit):
                            key_tokens.append(modifier)

                key_tokens.sort()
                if key is not None:
                    key_tokens.append(key)
                key_events.append(
                    events.Key(
                        "+".join(key_tokens),
                        text
                        or (
                            None
                            if modifiers
                            else SPECIAL_KEY_TO_CHARACTER.get(key, None)
                        ),
                    )
                )
            return key_events

    class EofAwareLinuxDriver(LinuxDriver):
        """Linux/macOS input loop with EOF exit, disambiguate-only Kitty mode and IME guard.

        Upstream treats an empty stdin read as "no data this turn" and keeps
        polling: once the pseudo-terminal master is closed (or stdin reaches
        EOF), ``select`` reports the descriptor readable forever while every
        read returns ``b""``, so the input thread spins at 100% CPU and the
        app never exits. This override exits the app on the empty read or on
        a terminal read that fails with an I/O error.

        During ``start_application_mode``, the Kitty keyboard protocol push is
        narrowed from flag 25 (which enables ``REPORT_ALL_KEYS``) to flag 1
        (``DISAMBIGUATE_ESCAPE_CODES``), preserving ``Shift+Enter`` / ``Esc``
        disambiguation while keeping IME composition on the terminal's normal
        text path. Each read chunk also runs through
        :func:`_filter_ime_burst_events` so a trailing Enter leaked in the same
        read as committed text does not submit prematurely.
        """

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._intercept_kitty_push = False

        def start_application_mode(self) -> None:
            self._intercept_kitty_push = True
            try:
                super().start_application_mode()
            finally:
                self._intercept_kitty_push = False

        def write(self, data: str) -> None:
            if self._intercept_kitty_push and _KITTY_PUSH_RE.match(data):
                data = _KITTY_DISAMBIGUATE_SEQ
            super().write(data)

        def run_input_thread(self) -> None:
            selector = selectors.SelectSelector()
            selector.register(self.fileno, selectors.EVENT_READ)
            fileno = self.fileno
            EVENT_READ = selectors.EVENT_READ
            parser = ImeAwareXTermParser(self._debug)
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
                        batch = _filter_ime_burst_events(list(feed(unicode_data)))
                        for event in batch:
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
                    for _rest in feed(""):
                        pass
                except (EOFError, ParseError):
                    pass

    class ChatScreen(Screen):
        """Default screen with a stale-compositor guard for text selection.

        textual 8.2.8 rebuilds every ``Markdown.update()`` by removing all old
        paragraph blocks and mounting new ones; until the compositor refreshes
        its spatial map, that map still hands out the detached paragraphs.
        A ``MouseDown`` on one of them makes the upstream selection-start path
        dereference ``container.region`` on a ``None`` parent and crash the
        whole TUI with ``AttributeError`` (Textualize/textual#6643, unfixed in
        any released textual version). Filtering detached widgets out of the
        hit test makes such a click a no-op - matching how upstream already
        treats detached widgets in the drag-update and copy paths - while
        selection and copy on live widgets keep working unchanged.
        """

        def get_widget_and_offset_at(self, x: int, y: int) -> tuple[Any, Any]:
            widget, offset = super().get_widget_and_offset_at(x, y)
            if (
                widget is not None
                and not isinstance(widget, Screen)
                and not widget.is_attached
            ):
                return None, None
            return widget, offset

    def _key_help_lines() -> list[str]:
        """The shared key contract text for /help and the ``?`` screen."""
        return [
            "keys:",
            "  enter            send the draft",
            "  shift+enter      insert a newline (alt+enter when reported by"
            " the terminal)",
            "  \\ + enter        continue the line (the trailing \\ is removed)",
            "  ctrl+c           stop the running turn or clear the draft;"
            " press twice to quit",
            "  esc              close the command menu or modal dialogs",
            "  ctrl+d           delete right; quit when the draft is empty and"
            " idle",
            "  ctrl+r           search this session's input history",
            "  ctrl+o           collapse or expand finished turns",
            "  ctrl+t           toggle final-result-only view (also /view)",
            "  up / down        recall queued messages and earlier drafts"
            " (moves the cursor first in multi-line input)",
            "  ctrl+w / ctrl+u / ctrl+k   delete word / line start / line end;"
            " ctrl+y pastes the deletion back; ctrl+_ undoes",
            "  pageup / pagedown, ctrl+end   read the conversation back, jump"
            " to the latest",
            "  ?                open this help (when the draft is empty)",
            "text:",
            "  a single-line draft starting with '/' is parsed as a command;",
            "  start the draft with '\\' to send it as plain text; multi-line",
            "  drafts are always sent as text; pasted text is never executed.",
        ]

    class ConversationView(VerticalScroll):
        """Scrollable transcript that reports whether the user is at the bottom."""

        def __init__(
            self, *args: Any, on_follow_change: Callable[[bool], None], **kwargs: Any
        ) -> None:
            super().__init__(*args, **kwargs)
            self._on_follow_change = on_follow_change

        def watch_scroll_y(self, old_value: float, new_value: float) -> None:
            super().watch_scroll_y(old_value, new_value)
            self._on_follow_change(self.is_vertical_scroll_end)

    class ChatInput(TextArea):
        """The chat draft editor.

        Enter submits, shift+enter (and alt+enter when the terminal reports it)
        inserts a newline, and the app layer decides between send, queue and
        commands. All routing happens in ``_on_key`` so the widget's default
        bindings (copy on ctrl+c, redo on ctrl+y, escape focus moves) never
        swallow chat keys. Bracketed paste arrives as one ``Paste`` event and
        is inserted as text - it can never trigger a submit by itself.
        """

        BINDINGS = [
            Binding("enter", "submit", "Send", show=True),
            Binding("shift+enter", "newline", "Newline", show=True),
            Binding("ctrl+r", "history_search", "Search", show=True),
            Binding("ctrl+o", "toggle_turns", "Collapse", show=True),
            Binding("ctrl+t", "toggle_view", "Final only", show=True),
            Binding("alt+b", "cursor_word_left", show=False),
            Binding("alt+f", "cursor_word_right", show=False),
        ]

        def __init__(self, **kwargs: Any) -> None:
            super().__init__("", **kwargs)
            self._last_kill: str = ""
            self._height_lines: int = 0  # forces the first height write

        def on_mount(self) -> None:
            self._refresh_height()

        # ---- height ------------------------------------------------------------

        def _refresh_height(self) -> None:
            try:
                lines = self.wrapped_document.height
            except Exception:  # noqa: BLE001 - before the first layout pass
                lines = self.document.line_count
            lines = max(_INPUT_MIN_HEIGHT, min(_INPUT_MAX_HEIGHT, lines))
            total = lines + _INPUT_BORDER_ROWS
            if total != self._height_lines:
                self._height_lines = total
                self.styles.height = total

        # ---- editing helpers ---------------------------------------------------

        def _line_ends_with_continuation(self) -> bool:
            row = self.cursor_location[0]
            return self.document.get_line(row).endswith("\\")

        def _strip_continuation_and_newline(self) -> None:
            row, _column = self.cursor_location
            line = self.document.get_line(row)
            self.delete((row, len(line) - 1), (row, len(line)))
            self.insert("\n")

        def _capture_kill(self, key: str) -> None:
            """Record the text the upcoming delete binding will remove."""
            if self.selected_text:
                self._last_kill = self.selected_text
                return
            cursor = self.cursor_location
            if key == "ctrl+w":
                target = self.get_cursor_word_left_location()
            elif key == "ctrl+u":
                target = (cursor[0], 0)
            else:  # ctrl+k: to line end, or the newline when at the line end
                line = self.document.get_line(cursor[0])
                if cursor[1] < len(line):
                    target = (cursor[0], len(line))
                elif cursor[0] < self.document.line_count - 1:
                    self._last_kill = "\n"
                    return
                else:
                    return
            if target is None:
                return
            start, end = sorted((target, cursor))
            if start != end:
                self._last_kill = self.get_text_range(start, end)

        def _yank(self) -> None:
            if self._last_kill:
                self.insert(self._last_kill)

        # ---- display-line geometry (wrap-aware up/down boundaries) ----------

        def _display_row(self) -> int:
            try:
                return self.wrapped_document.location_to_offset(self.cursor_location).y
            except Exception:  # noqa: BLE001 - before the first layout pass
                return self.cursor_location[0]

        def _at_first_display_row(self) -> bool:
            return self._display_row() == 0

        def _at_last_display_row(self) -> bool:
            try:
                total = self.wrapped_document.height
            except Exception:  # noqa: BLE001 - before the first layout pass
                total = self.document.line_count
            return self._display_row() >= total - 1

        # ---- key routing ---------------------------------------------------------

        async def _on_key(self, event: Any) -> None:
            """Route chat keys before any binding and before TextArea's insert.

            Textual dispatches ``_on_key`` handlers for every class in the
            MRO until ``prevent_default``: a handled key here stops and
            prevents, so TextArea's insertion logic (enter → newline,
            escape → focus move) and the widget bindings (ctrl+c → copy,
            ctrl+y → redo) never see it. Unhandled keys fall through to
            TextArea's own handling via the dispatcher - do not call
            ``super()._on_key`` here or characters insert twice.
            """
            app = self.app
            key = event.key
            if key != "ctrl+c":
                # any other operation cancels the double-ctrl+c exit window
                app.cancel_exit_window()
            handled = True
            if key == "enter":
                # Defensive guard: if an extended-key enter event still carries
                # printable IME text, insert it instead of submitting.
                if (
                    event.is_printable
                    and isinstance(event.character, str)
                    and event.character not in ("\r", "\n")
                ):
                    self.insert(event.character)
                elif self._line_ends_with_continuation():
                    self._strip_continuation_and_newline()
                else:
                    app.handle_enter()
            elif key in ("shift+enter", "alt+enter"):
                self.insert("\n")
            elif key == "ctrl+j":
                # Ctrl+J newline is removed; consume raw LF / Ctrl+J as a no-op
                # so neither inserts a newline nor gets misread as submit.
                handled = True
            elif key == "ctrl+c":
                app.handle_ctrl_c()
            elif key == "escape":
                app.handle_escape()
            elif key == "ctrl+d":
                if not self.text and not app.turn_running:
                    app.request_exit()
                else:
                    handled = False  # default delete-right
            elif key == "ctrl+r":
                app.open_history_search()
            elif key == "ctrl+o":
                app.toggle_completed_turns()
            elif key == "ctrl+t":
                app.toggle_final_only()
            elif key == "up":
                app.handle_input_up(self)
            elif key == "down":
                app.handle_input_down(self)
            elif key in ("pageup", "pagedown", "ctrl+end"):
                # read the conversation without touching the draft
                app.scroll_conversation(
                    {"pageup": "page_up", "pagedown": "page_down", "ctrl+end": "end"}[key]
                )
            elif key == "tab":
                handled = app.handle_input_tab(self)
            elif key == "ctrl+y":
                self._yank()
            elif key in ("ctrl+w", "ctrl+u", "ctrl+k"):
                self._capture_kill(key)
                handled = False  # the widget's delete binding performs it
            elif key in ("ctrl+underscore", "ctrl+z"):
                self.action_undo()
            elif key == "question_mark":
                if self.text == "":
                    app.open_key_help()
                else:
                    handled = False  # plain character
            else:
                handled = False
            if handled:
                event.stop()
                event.prevent_default()

        # display actions: routing happens in _on_key, these keep the footer
        # honest and stay correct if a binding ever fires directly.
        def action_submit(self) -> None:
            self.app.handle_enter()

        def action_newline(self) -> None:
            self.insert("\n")

        def action_history_search(self) -> None:
            self.app.open_history_search()

        def action_toggle_turns(self) -> None:
            self.app.toggle_completed_turns()

        def action_toggle_view(self) -> None:
            self.app.toggle_final_only()

    class ActivityRow(Static):
        """One tool call line (``→ Name ok``) with an expandable detail block.

        Clicking the row, or focusing it and pressing enter/space, toggles
        the detail block below it; the row text stays byte-identical to the
        pre-existing single-line activity contract.
        """

        can_focus = True

        BINDINGS = [
            Binding("enter", "toggle_detail", show=False),
            Binding("space", "toggle_detail", show=False),
        ]

        def __init__(self, turn: Any, name: str, call_id: str) -> None:
            super().__init__(f"→ {name}", markup=False, classes="activity")
            self.turn = turn
            self.call_id = call_id

        def action_toggle_detail(self) -> None:
            self.app.toggle_tool_detail(self.turn, self.call_id)

        def on_click(self, _event: Any) -> None:
            self.app.toggle_tool_detail(self.turn, self.call_id)

    class TurnSummary(Static):
        """Collapsed finished-turn summary: reply preview plus tool stats.

        Visible only while the turn is collapsed (and outside final-only
        view); clicking it, or focusing it and pressing enter/space,
        restores the full turn content.
        """

        can_focus = True

        BINDINGS = [
            Binding("enter", "toggle_turn", show=False),
            Binding("space", "toggle_turn", show=False),
        ]

        def __init__(self, turn: Any, text: str) -> None:
            super().__init__(text, markup=False, classes="turn-summary")
            self.turn = turn

        def action_toggle_turn(self) -> None:
            self.app.toggle_turn_collapsed(self.turn)

        def on_click(self, _event: Any) -> None:
            self.app.toggle_turn_collapsed(self.turn)

    class CommandMenu:
        """Mixin-free helper: state for the slash-command candidate menu."""

        def __init__(self) -> None:
            self.matches: list[dict[str, str]] = []
            self.index: int = 0

    class ModelPickerScreen(ModalScreen[Any]):
        """Searchable modal model selection, grouped by provider.

        The result is ``(entry, thinking)`` on confirmation, ``None`` on
        cancellation. Focus stays in the search input while up/down move the
        option highlight (skipping disabled provider headers). The thinking
        page opens on top of this screen, so cancelling it returns here with
        nothing applied; only a confirmed thinking choice dismisses this screen.
        """

        CSS = """
        ModelPickerScreen {
            align: center middle;
        }
        #model-picker {
            width: 70;
            max-height: 80%;
            border: tall $panel;
            background: $surface;
            padding: 1 2;
        }
        #model-picker-status {
            height: auto;
            color: $text-muted;
        }
        #model-picker #modal-exit-hint {
            height: auto;
            color: $warning;
            display: none;
        }
        #model-picker OptionList {
            height: auto;
            max-height: 14;
        }
        #model-picker OptionList > .option-list--option-highlighted {
            color: $block-cursor-foreground;
            background: $block-cursor-background;
            text-style: $block-cursor-text-style;
        }
        """

        BINDINGS = [
            Binding("escape", "cancel", "Cancel"),
        ]

        def __init__(
            self,
            groups: list[tuple[str, tuple[Any, ...]]],
            current_id: str,
        ) -> None:
            super().__init__()
            self._groups = groups
            self._current_id = current_id
            self._entries_by_id: dict[str, Any] = {}
            for _label, entries in groups:
                for entry in entries:
                    self._entries_by_id[entry.id] = entry

        def compose(self) -> ComposeResult:
            with Vertical(id="model-picker"):
                yield Static(
                    "Select a model - type to filter, ↑/↓ navigate, enter confirms, esc cancels",
                    classes="picker-title",
                )
                yield Input(
                    placeholder="filter by provider, name or id…", id="picker-search"
                )
                yield Static("", id="model-picker-status", markup=False)
                yield OptionList(id="model-picker-options")
                yield Static("", id="modal-exit-hint", markup=False)

        def on_mount(self) -> None:
            self._populate("")
            self.call_after_refresh(self.query_one("#picker-search", Input).focus)

        def set_exit_hint(self, text: str | None) -> None:
            try:
                hint = self.query_one("#modal-exit-hint", Static)
            except Exception:  # noqa: BLE001 - teardown races
                return
            hint.update(text or "")
            hint.display = bool(text)

        def on_key(self, event: Any) -> None:
            if event.key != "ctrl+c":
                self.app.cancel_exit_window()
            try:
                search = self.query_one("#picker-search", Input)
                option_list = self.query_one("#model-picker-options", OptionList)
            except Exception:  # noqa: BLE001 - teardown races
                return
            if self.focused is search:
                if event.key == "down":
                    option_list.action_cursor_down()
                    event.stop()
                    event.prevent_default()
                elif event.key == "up":
                    option_list.action_cursor_up()
                    event.stop()
                    event.prevent_default()
                elif event.key == "pagedown":
                    option_list.action_page_down()
                    event.stop()
                    event.prevent_default()
                elif event.key == "pageup":
                    option_list.action_page_up()
                    event.stop()
                    event.prevent_default()

        def on_mouse_down(self, _event: Any) -> None:
            self.app.cancel_exit_window()

        def _populate(self, query: str) -> None:
            option_list = self.query_one("#model-picker-options", OptionList)
            option_list.clear_options()
            needle = query.strip().lower()
            shown = 0
            highlight_index = -1
            first_selectable = -1
            for label, entries in self._groups:
                group_matched = needle in label.lower()
                if needle and not group_matched:
                    matching = [
                        entry
                        for entry in entries
                        if needle in entry.id.lower()
                        or needle in str(getattr(entry, "name", "") or "").lower()
                        or needle in entry.display_provider.lower()
                    ]
                    if not matching:
                        continue
                    entries = matching
                option_list.add_option(Option(f"── {label} ──", disabled=True))
                for entry in entries:
                    index = option_list.option_count  # index of the option below
                    marker = "● " if entry.id == self._current_id else "  "
                    option_list.add_option(Option(f"{marker}{entry.id}", id=entry.id))
                    if entry.id == self._current_id:
                        highlight_index = index
                    if first_selectable < 0:
                        first_selectable = index
                    shown += 1
            if shown:
                option_list.highlighted = (
                    highlight_index if highlight_index >= 0 else first_selectable
                )
            else:
                option_list.highlighted = None
            status = self.query_one("#model-picker-status", Static)
            status.update(
                f"{shown} models" if shown else f"no model matches {query.strip()!r}"
            )

        def on_input_changed(self, event: Input.Changed) -> None:
            if event.input.id == "picker-search":
                self.app.cancel_exit_window()
                self._populate(event.value)

        def on_input_submitted(self, event: Input.Submitted) -> None:
            if event.input.id == "picker-search":
                self.app.cancel_exit_window()
                self._select_highlighted()

        def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
            self.app.cancel_exit_window()
            self._select_highlighted()

        def _select_highlighted(self) -> None:
            option_list = self.query_one("#model-picker-options", OptionList)
            highlighted = option_list.highlighted
            if highlighted is None:
                return
            option = option_list.get_option_at_index(highlighted)
            if option.disabled or option.id is None:
                return
            entry = self._entries_by_id.get(option.id)
            if entry is None:
                return
            from ..core.agent_models import thinking_choices

            choices = thinking_choices(entry)
            if not choices:
                self.dismiss((entry, None))
                return
            app = self.app
            if entry.id == app.current_entry.id and app.current_thinking is not None:
                preselect = next(
                    (
                        index + 1
                        for index, choice in enumerate(choices)
                        if choice.label == app.current_thinking.label
                    ),
                    0,
                )
            else:
                preselect = 0  # provider default for a different model
            self.app.push_screen(
                ThinkingPickerScreen(entry.id, choices, preselect),
                self._thinking_result(entry),
            )

        def _thinking_result(self, entry: Any) -> Callable[[Any], None]:
            def _apply(choice: Any) -> None:
                if choice is _THINKING_CANCEL:
                    try:
                        self.call_after_refresh(
                            self.query_one("#picker-search", Input).focus
                        )
                    except Exception:  # noqa: BLE001 - teardown races
                        pass
                    return  # back on the list, nothing changed
                thinking = None if choice is _THINKING_DEFAULT else choice
                self.dismiss((entry, thinking))

            return _apply

        def action_cancel(self) -> None:
            self.app.cancel_exit_window()
            self.dismiss(None)

    class ThinkingPickerScreen(ModalScreen[Any]):
        """Modal thinking-intensity selection for one model.

        Dismisses with a confirmed choice, ``_THINKING_DEFAULT`` for the
        provider default, or ``_THINKING_CANCEL`` - cancellation never
        applies anything.
        """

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
        #thinking-picker #modal-exit-hint {
            height: auto;
            color: $warning;
            display: none;
        }
        #thinking-picker OptionList {
            height: auto;
            max-height: 12;
        }
        """

        BINDINGS = [
            Binding("escape", "cancel", "Back"),
        ]

        def __init__(
            self, model_id: str, choices: list[Any], preselect: int = 0
        ) -> None:
            super().__init__()
            self._model_id = model_id
            self._choices = choices
            self._preselect = preselect

        def compose(self) -> ComposeResult:
            with Vertical(id="thinking-picker"):
                yield Static(
                    f"Thinking intensity for {self._model_id} - ↑/↓ select, enter confirms,"
                    " esc goes back",
                    classes="picker-title",
                )
                option_list = OptionList(id="thinking-picker-options")
                option_list.add_option(Option("provider default", id="default"))
                for index, choice in enumerate(self._choices):
                    option_list.add_option(Option(choice.label, id=str(index)))
                yield option_list
                yield Static("", id="modal-exit-hint", markup=False)

        def on_mount(self) -> None:
            option_list = self.query_one("#thinking-picker-options", OptionList)
            option_list.highlighted = max(0, min(self._preselect, len(self._choices)))
            self.call_after_refresh(option_list.focus)

        def set_exit_hint(self, text: str | None) -> None:
            try:
                hint = self.query_one("#modal-exit-hint", Static)
            except Exception:  # noqa: BLE001 - teardown races
                return
            hint.update(text or "")
            hint.display = bool(text)

        def on_key(self, event: Any) -> None:
            if event.key != "ctrl+c":
                self.app.cancel_exit_window()

        def on_mouse_down(self, _event: Any) -> None:
            self.app.cancel_exit_window()

        def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
            self.app.cancel_exit_window()
            option_id = event.option.id
            if option_id == "default":
                self.dismiss(_THINKING_DEFAULT)
                return
            try:
                self.dismiss(self._choices[int(option_id)])
            except (IndexError, ValueError):
                self.dismiss(_THINKING_CANCEL)

        def action_cancel(self) -> None:
            self.app.cancel_exit_window()
            self.dismiss(_THINKING_CANCEL)

    class HistorySearchScreen(ModalScreen[str | None]):
        """Ctrl+R search over this session's input history.

        Enter dismisses with the selected text (placed into the input for
        editing); esc dismisses with ``None`` leaving the draft untouched.
        """

        CSS = """
        HistorySearchScreen {
            align: center middle;
        }
        #history-search {
            width: 70;
            max-height: 80%;
            border: tall $panel;
            background: $surface;
            padding: 1 2;
        }
        #history-search-status {
            height: auto;
            color: $text-muted;
        }
        #history-search #modal-exit-hint {
            height: auto;
            color: $warning;
            display: none;
        }
        #history-search OptionList {
            height: auto;
            max-height: 12;
        }
        #history-search OptionList > .option-list--option-highlighted {
            color: $block-cursor-foreground;
            background: $block-cursor-background;
            text-style: $block-cursor-text-style;
        }
        """

        BINDINGS = [
            Binding("escape", "cancel", "Cancel"),
        ]

        def __init__(self, history: list[str]) -> None:
            super().__init__()
            self._history = list(history)

        def compose(self) -> ComposeResult:
            with Vertical(id="history-search"):
                yield Static(
                    "Search input history - enter brings the result to the"
                    " input, esc keeps the draft",
                    classes="picker-title",
                )
                yield Input(placeholder="search…", id="history-query")
                yield Static("", id="history-search-status", markup=False)
                yield OptionList(id="history-options")
                yield Static("", id="modal-exit-hint", markup=False)

        def on_mount(self) -> None:
            self._populate("")
            self.call_after_refresh(self.query_one("#history-query", Input).focus)

        def set_exit_hint(self, text: str | None) -> None:
            try:
                hint = self.query_one("#modal-exit-hint", Static)
            except Exception:  # noqa: BLE001 - teardown races
                return
            hint.update(text or "")
            hint.display = bool(text)

        def on_key(self, event: Any) -> None:
            if event.key != "ctrl+c":
                self.app.cancel_exit_window()
            try:
                query = self.query_one("#history-query", Input)
                option_list = self.query_one("#history-options", OptionList)
            except Exception:  # noqa: BLE001 - teardown races
                return
            if self.focused is query:
                if event.key == "down":
                    option_list.action_cursor_down()
                    event.stop()
                    event.prevent_default()
                elif event.key == "up":
                    option_list.action_cursor_up()
                    event.stop()
                    event.prevent_default()
                elif event.key == "pagedown":
                    option_list.action_page_down()
                    event.stop()
                    event.prevent_default()
                elif event.key == "pageup":
                    option_list.action_page_up()
                    event.stop()
                    event.prevent_default()

        def on_mouse_down(self, _event: Any) -> None:
            self.app.cancel_exit_window()

        def _populate(self, query: str) -> None:
            option_list = self.query_one("#history-options", OptionList)
            option_list.clear_options()
            needle = query.strip().lower()
            shown = 0
            for original_index in range(len(self._history) - 1, -1, -1):
                text = self._history[original_index]
                if needle and needle not in text.lower():
                    continue
                label = text.replace("\n", " ⏎ ")
                option_list.add_option(Option(label[:100], id=str(original_index)))
                shown += 1
                if shown >= 200:
                    break
            if shown:
                option_list.highlighted = 0  # newest match preselected
            else:
                option_list.highlighted = None
            status = self.query_one("#history-search-status", Static)
            status.update(
                f"{shown} matches" if shown else f"no history matches {query.strip()!r}"
            )

        def on_input_changed(self, event: Input.Changed) -> None:
            if event.input.id == "history-query":
                self.app.cancel_exit_window()
                self._populate(event.value)

        def on_input_submitted(self, event: Input.Submitted) -> None:
            if event.input.id == "history-query":
                self.app.cancel_exit_window()
                self._bring_back()

        def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
            self.app.cancel_exit_window()
            self._bring_back()

        def _bring_back(self) -> None:
            option_list = self.query_one("#history-options", OptionList)
            highlighted = option_list.highlighted
            if highlighted is None:
                return
            option = option_list.get_option_at_index(highlighted)
            if option.id is None:
                return
            index = int(option.id)
            if 0 <= index < len(self._history):
                self.dismiss(self._history[index])

        def action_cancel(self) -> None:
            self.app.cancel_exit_window()
            self.dismiss(None)

    class HelpScreen(ModalScreen[None]):
        """The ``?`` shortcut help: keys, commands and session details."""

        CSS = """
        HelpScreen {
            align: center middle;
        }
        #help-screen {
            width: 80;
            max-height: 85%;
            border: tall $panel;
            background: $surface;
            padding: 1 2;
        }
        #help-screen VerticalScroll {
            height: auto;
            max-height: 100%;
        }
        #help-screen #modal-exit-hint {
            height: auto;
            color: $warning;
            display: none;
        }
        """

        BINDINGS = [
            Binding("escape", "close", "Close"),
        ]

        def __init__(self, session_info: str) -> None:
            super().__init__()
            self._session_info = session_info

        def compose(self) -> ComposeResult:
            with Vertical(id="help-screen"):
                yield VerticalScroll(
                    Static(self._session_info, markup=False, classes="picker-title"),
                    Static("\n".join(_key_help_lines()), markup=False),
                )
                yield Static("", id="modal-exit-hint", markup=False)

        def set_exit_hint(self, text: str | None) -> None:
            try:
                hint = self.query_one("#modal-exit-hint", Static)
            except Exception:  # noqa: BLE001 - teardown races
                return
            hint.update(text or "")
            hint.display = bool(text)

        def on_key(self, event: Any) -> None:
            if event.key != "ctrl+c":
                self.app.cancel_exit_window()

        def on_mouse_down(self, _event: Any) -> None:
            self.app.cancel_exit_window()

        def action_close(self) -> None:
            self.app.cancel_exit_window()
            self.dismiss(None)

    class AgentTuiApp(App[None]):
        """Interactive conversation with the built-in agent loop."""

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
        #header {
            height: 1;
            padding: 0 1;
            background: $panel;
            overflow: hidden;
        }
        #workspace-bar {
            height: auto;
            max-height: 5;
            padding: 0 1;
            background: $panel;
            color: $text-muted;
        }
        #conversation {
            height: 1fr;
            padding: 0 1;
        }
        #status {
            height: 1;
            padding: 0 1;
            color: $text-muted;
        }
        #queue-view {
            height: auto;
            max-height: 6;
            padding: 0 1;
            color: $secondary;
            display: none;
        }
        #command-menu {
            height: auto;
            max-height: 6;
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
        }
        .user-msg {
            color: $accent;
            margin-top: 1;
        }
        .assistant-msg {
            margin-top: 1;
        }
        .assistant-interim {
            color: $text-muted;
            margin-top: 1;
        }
        .thinking {
            color: $text-muted;
            border-left: wide $panel;
            margin-top: 1;
            padding-left: 1;
        }
        .tool-detail {
            color: $text-muted;
            border-left: wide $panel;
            margin-top: 1;
            margin-left: 2;
            padding-left: 1;
        }
        .turn-summary {
            color: $text-muted;
            margin-top: 1;
        }
        .turn {
            height: auto;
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
            self._entry = entry
            self._tools = tools
            resolved_root = getattr(tools, "root", None)
            self._workspace = (
                resolved_root
                if isinstance(resolved_root, Path)
                else Path(workspace).resolve()
            )
            self._config_path = (
                Path(config_path) if config_path is not None else _default_models_path()
            )
            self._catalog_loader = catalog_loader
            self._model_lister = model_lister
            self._provider_saver = provider_saver
            self._session_factory = session_factory
            self._thinking = thinking
            self._session = session_factory(entry, tools, thinking)
            self._turn_running = False
            self._stopping = False
            self._switching = False
            self._activity: dict[str, dict[str, Any]] = {}
            # per-turn conversation state, in submission order
            self._turns: list[_TurnState] = []
            self._active_turn: _TurnState | None = None
            # session-wide view mode: hide process blocks, keep outcomes
            self._final_only = False
            # last ctrl+o direction, flipped on every press
            self._turns_collapsed = False
            # follow/unread state for the conversation transcript
            self._follow = True
            self._unread = 0
            # queue of follow-up messages while a turn runs
            self._queue: list[str] = []
            self._queue_paused = False
            # this-session input history (drafts cleared by ctrl+c included)
            self._history: list[str] = []
            self._hist_pos: int | None = None
            self._hist_draft = ""
            self._hist_cursor: Any = None
            # command menu
            self._menu_open = False
            self._menu: CommandMenu = CommandMenu()
            # ctrl+c exit window (second press within 2s quits)
            self._exit_window_open = False
            self._exit_prompt_text: str = _EXIT_CONFIRM_TEXT
            self._exit_timer: Any = None
            self._exit_pending = False
            # last turn outcome, shown until the next user action
            self._last_outcome: str = ""
            self._first_token_seen = False

        # ---- test/caller surface ------------------------------------------------

        @property
        def turn_running(self) -> bool:
            """Whether a turn is currently running."""
            return self._turn_running

        @property
        def queued_messages(self) -> tuple[str, ...]:
            """The follow-up messages waiting to run after the current turn."""
            return tuple(self._queue)

        @property
        def queue_paused(self) -> bool:
            """Whether the queue is paused after a cancel or failure."""
            return self._queue_paused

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

        @property
        def workspace_path(self) -> Path:
            """Resolved absolute path of the active tool workspace."""
            return self._workspace

        def workspace_text(self) -> str:
            return f"workspace: {self._workspace}"

        def header_text(self) -> str:
            entry = self._entry
            text = f"model: {entry.id} · {entry.display_provider}"
            if self._thinking is not None:
                # the label already reads "thinking: <intensity>"
                text += f" · {self._thinking.label}"
            text += " · view: final-only" if self._final_only else " · view: full"
            return text

        def _session_info(self) -> str:
            entry = self._entry
            info = (
                f"model: {entry.id}\n"
                f"provider: {entry.display_provider}  protocol: {entry.protocol}\n"
                f"workspace: {self._workspace}"
            )
            if self._thinking is not None:
                info += f"\n{self._thinking.label}"
            return info

        # ---- layout -----------------------------------------------------------

        def compose(self) -> ComposeResult:
            yield Static(self.header_text(), id="header", markup=False)
            yield Static(self.workspace_text(), id="workspace-bar", markup=False)
            yield ConversationView(
                id="conversation", on_follow_change=self._set_follow
            )
            yield Static("", id="status", markup=False)
            yield Static("", id="queue-view", markup=False)
            yield Vertical(id="command-menu")
            yield ChatInput(id="input")
            yield Footer()

        def on_mount(self) -> None:
            self.query_one("#input", ChatInput).focus()
            self._update_status()

        @property
        def _conversation(self) -> ConversationView:
            return self.query_one("#conversation", ConversationView)

        @property
        def _input(self) -> ChatInput:
            return self.query_one("#input", ChatInput)

        @property
        def _status_widget(self) -> Static:
            return self.query_one("#status", Static)

        # ---- conversation blocks -----------------------------------------------

        def _post_to(self, container: Any, widget: Any) -> None:
            if not self._follow:
                self._unread += 1
            container.mount(widget)
            self.call_after_refresh(self._scroll_after_post)

        def _post(self, widget: Static | Markdown) -> None:
            self._post_to(self._conversation, widget)

        def _scroll_after_post(self) -> None:
            if self._follow:
                self._conversation.scroll_end(animate=False)
            self._update_status()

        def _set_follow(self, at_bottom: bool) -> None:
            self._follow = at_bottom
            if at_bottom and self._unread:
                self._unread = 0
                self._update_status()

        def scroll_conversation(self, direction: str) -> None:
            view = self._conversation
            if direction == "page_up":
                view.scroll_page_up(animate=False)
            elif direction == "page_down":
                view.scroll_page_down(animate=False)
            else:  # "end"
                view.scroll_end(animate=False)

        def _post_line(self, text: str, classes: str) -> Static:
            """Post a session-level line outside any turn block."""
            widget = Static(text, classes=classes, markup=False)
            self._post(widget)
            return widget

        def _post_turn_line(self, turn: _TurnState, text: str, classes: str) -> Static:
            """Post a line inside ``turn``; errors never hide, notes follow
            the turn's collapse / final-only visibility."""
            widget = Static(text, classes=classes, markup=False)
            if classes == "error":
                widget.display = True
            elif classes == "note":
                widget.display = (not turn.collapsed) or self._final_only
            self._post_to(turn.container, widget)
            return widget

        def _render_error_block(
            self, turn: _TurnState, code: str, message: str, next_steps: Any
        ) -> None:
            lines = [f"error[{code}]: {message}"]
            lines.extend(f"  next: {step}" for step in next_steps or ())
            self._post_turn_line(turn, "\n".join(lines), "error")

        def _post_files_note(self, turn: _TurnState, files: Any) -> None:
            if not files:
                return
            self._post_turn_line(turn, "files: " + ", ".join(files), "note")

        def _post_activity(self, turn: _TurnState, event: Any) -> None:
            """Mount one tool row plus its (collapsed) detail block.

            The row text is the compact single line; the detail block is
            filled on demand from the recorded arguments and result envelope.
            """
            row = ActivityRow(turn, event.name, event.call_id)
            row.display = not self._final_only
            detail = Static("", classes="tool-detail", markup=False)
            detail.expanded = False
            detail.display = False
            entry: dict[str, Any] = {
                "name": event.name,
                "row": row,
                "detail": detail,
                "arguments": getattr(event, "arguments", None),
                "raw_args": getattr(event, "raw_args", None),
                "envelope": None,
                "finished": False,
                "expanded": False,
            }
            turn.activities[event.call_id] = entry
            self._activity[event.call_id] = entry
            turn.tool_total += 1
            self._post_to(turn.container, row)
            self._post_to(turn.container, detail)
            self._update_status()

        def _finish_activity(self, turn: _TurnState, event: Any) -> None:
            entry = self._activity.pop(event.call_id, None)
            if entry is None:
                return
            name, row = entry["name"], entry["row"]
            if event.ok:
                row.update(f"→ {name} ok")
                turn.tool_ok += 1
            else:
                row.update(f"→ {name} failed ({event.error_code})")
                turn.tool_failed += 1
            entry["envelope"] = (
                event.result if isinstance(getattr(event, "result", None), dict) else None
            )
            entry["finished"] = True
            if entry["expanded"]:
                entry["detail"].update(_tool_detail_text(entry))
            self._update_status()

        def _abandon_activity(self, label: str) -> None:
            """Mark calls that never finished (started-minus-finished shows
            up as the cancelled share of the turn summary)."""
            for entry in self._activity.values():
                entry["row"].update(f"→ {entry['name']} {label}")
                entry["finished"] = True
            self._activity.clear()

        # ---- turn view state -----------------------------------------------------

        def _process_visible(self, turn: _TurnState) -> bool:
            """Process blocks (thinking / interim text / tool rows / details)
            show only in expanded turns outside final-only view."""
            return not turn.collapsed and not self._final_only

        def _apply_turn_visibility(self, turn: _TurnState) -> None:
            """Recompute every widget's visibility for collapse / final-only."""
            if turn.container is None:
                return
            show_process = self._process_visible(turn)
            show_outcome = (not turn.collapsed) or self._final_only
            show_summary = turn.collapsed and not self._final_only
            for widget in turn.container.children:
                classes = set(widget.classes)
                if classes & {"thinking", "assistant-interim", "activity"}:
                    widget.display = show_process
                elif "tool-detail" in classes:
                    widget.display = show_process and bool(getattr(widget, "expanded", False))
                elif classes & {"assistant-msg", "note"}:
                    widget.display = show_outcome
                elif "turn-summary" in classes:
                    widget.display = show_summary
                # ".user-msg" and ".error" always stay visible

        def _turn_summary_text(self, turn: _TurnState) -> str:
            if turn.final_reply is not None:
                preview = self._one_line(turn.final_reply) or "(empty reply)"
            elif turn.terminal == "failed":
                preview = (
                    f"failed ({turn.terminal_code})"
                    if turn.terminal_code
                    else "failed"
                )
            else:
                preview = "cancelled"
            total = turn.tool_total
            if total == 0:
                stats = "0 tools"
            else:
                bits = []
                if turn.tool_ok:
                    bits.append(f"{turn.tool_ok} ok")
                if turn.tool_failed:
                    bits.append(f"{turn.tool_failed} failed")
                abandoned = total - turn.tool_ok - turn.tool_failed
                if abandoned:
                    bits.append(f"{abandoned} cancelled")
                label = "tool" if total == 1 else "tools"
                stats = f"{total} {label} ({', '.join(bits)})" if bits else f"{total} {label}"
            return f"▸ {preview} · {stats}"

        def _complete_active_turn(self) -> None:
            """Close the finished turn: mount its collapse summary (hidden
            until collapsed) and release it as the active turn."""
            turn = self._active_turn
            self._active_turn = None
            self._activity = {}
            if turn is None:
                return
            try:
                summary = TurnSummary(turn, self._turn_summary_text(turn))
                summary.display = turn.collapsed and not self._final_only
                turn.summary = summary
                self._post_to(turn.container, summary)
            except Exception:  # noqa: BLE001 - teardown races must not break exit
                pass

        # ---- view toggles -----------------------------------------------------------

        def toggle_completed_turns(self) -> None:
            """ctrl+o: collapse every finished turn, or expand them all.

            The running turn (if any) always stays fully expanded; a turn
            expanded or collapsed individually keeps its own state until the
            next ctrl+o flip.
            """
            finished = [
                turn for turn in self._turns if turn is not self._active_turn
            ]
            if not finished:
                return
            self._turns_collapsed = not self._turns_collapsed
            for turn in finished:
                turn.collapsed = self._turns_collapsed
                self._apply_turn_visibility(turn)
            self._update_status()

        def toggle_turn_collapsed(self, turn: _TurnState) -> None:
            """Click / enter / space on one finished turn's summary block."""
            if turn is self._active_turn:
                return
            turn.collapsed = not turn.collapsed
            self._apply_turn_visibility(turn)
            self._update_status()

        def toggle_final_only(self) -> None:
            """ctrl+t or /view: switch full process and final-only views."""
            self._final_only = not self._final_only
            for turn in self._turns:
                self._apply_turn_visibility(turn)
            self._update_header()
            self._update_status()

        def toggle_tool_detail(self, turn: _TurnState, call_id: str) -> None:
            """Expand or collapse one tool call's args / result detail."""
            entry = turn.activities.get(call_id)
            if entry is None:
                return
            entry["expanded"] = not entry["expanded"]
            detail = entry["detail"]
            detail.expanded = entry["expanded"]
            if entry["expanded"]:
                detail.update(_tool_detail_text(entry))
            detail.display = entry["expanded"] and self._process_visible(turn)

        # ---- streaming turn blocks -----------------------------------------------

        async def _append_thinking(self, turn: _TurnState, text: str) -> None:
            """Stream one reasoning delta into the request's thinking block."""
            block = turn.thinking
            if block is None:
                block = Static("", classes="thinking", markup=False)
                block.display = self._process_visible(turn)
                turn.thinking = block
                await turn.container.mount(block)
                self.call_after_refresh(self._scroll_after_post)
            turn.thinking_parts.append(text)
            block.update("".join(turn.thinking_parts))

        def _close_thinking(self, turn: _TurnState) -> None:
            turn.thinking = None
            turn.thinking_parts = []

        async def _append_reply_text(self, turn: _TurnState, text: str) -> None:
            """Stream one answer delta into the request's Markdown block."""
            markdown = turn.markdown
            if markdown is None:
                markdown = Markdown("", classes="assistant-msg")
                markdown.display = True  # the final answer shows in every view
                turn.markdown = markdown
                await turn.container.mount(markdown)
                self.call_after_refresh(self._scroll_after_post)
            turn.text_parts.append(text)
            await markdown.update("".join(turn.text_parts))

        def _close_request_blocks(self, turn: _TurnState) -> None:
            """The request moved on to tools or ended unfinished: demote its
            streamed text to interim process content and close thinking."""
            self._close_thinking(turn)
            markdown = turn.markdown
            if markdown is not None:
                markdown.remove_class("assistant-msg")
                markdown.add_class("assistant-interim")
                markdown.display = self._process_visible(turn)
                turn.markdown = None
            turn.text_parts = []

        # ---- status -------------------------------------------------------------

        def _update_status(self) -> None:
            if self._exit_window_open:
                text = self._exit_prompt_text
            elif self._stopping:
                text = "stopping…"
            elif self._turn_running:
                if not self._first_token_seen:
                    text = "waiting for the first token… (ctrl+c stops)"
                elif self._activity:
                    name = next(iter(self._activity.values()))["name"]
                    text = f"running tool: {name}… (ctrl+c stops)"
                else:
                    text = "generating… (ctrl+c stops)"
            elif self._queue_paused and self._queue:
                text = (
                    f"queue paused ({len(self._queue)} waiting) - enter"
                    " continues, up recalls the last one"
                )
            elif self._last_outcome == "failed":
                text = "last turn failed - try again, or /help for commands"
            elif self._last_outcome == "cancelled":
                text = "stopped"
            else:
                text = "ready - enter sends · shift+enter newline · / commands · ? help"
            if self._queue and not self._turn_running and not self._exit_window_open:
                text += f" · {len(self._queue)} queued"
            if self._unread and not self._follow and not self._exit_window_open:
                text += f" · ↓{self._unread} new (ctrl+end)"
            self._status_widget.update(text)

        # ---- input helpers --------------------------------------------------------

        def _set_input(self, text: str) -> None:
            box = self._input
            box.text = text
            box.move_cursor(box.document.end)
            box._refresh_height()

        def _refocus_input(self) -> None:
            self._input.focus()

        def on_text_area_changed(self, event: Any) -> None:
            """Every draft edit: keep the height, menu and status in sync.

            This fires for typing, shift+enter, undo, yank, paste and
            programmatic ``_set_input`` calls - the single point that reacts
            to text moves.
            """
            try:
                box = self._input
            except Exception:  # noqa: BLE001 - teardown may unmount first
                return
            if event.text_area is not box:
                return
            box._refresh_height()
            self._last_outcome = ""
            self._sync_command_menu()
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
            self._exit_timer = self.set_timer(
                _EXIT_WINDOW_SECONDS, self._expire_exit_window
            )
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

        # ---- enter: send / queue / commands ----------------------------------------

        def handle_enter(self) -> None:
            """Enter in the chat input: menu confirm, queue, command or send."""
            self.cancel_exit_window()
            self._last_outcome = ""
            if self._menu_open:
                self._menu_confirm()
                return
            text = self._input.text
            if not text.strip():
                # empty draft: an explicit enter resumes a paused queue
                if self._queue_paused and self._queue and not self._turn_running:
                    self._queue_paused = False
                    self._update_status()
                    self._maybe_start_next()
                return
            if text.startswith("\\") and "\n" not in text:
                # literal send: drop the leading backslash, never parse as command
                body = text[1:]
            elif text.startswith("/") and "\n" not in text:
                self._execute_command(text)
                return
            else:
                body = text
            self._record_history(body)
            self._set_input("")
            if self._turn_running or self._stopping:
                self._queue.append(body)
                self._refresh_queue_view()
                self._update_status()
                return
            if self._queue_paused:
                # submitting while paused is an explicit continue: the new
                # message runs after the preserved queue
                self._queue.append(body)
                self._queue_paused = False
                self._refresh_queue_view()
                self._maybe_start_next()
                return
            self._start_turn(body)

        # ---- commands -----------------------------------------------------------

        def _execute_command(self, text: str) -> None:
            command, _, argument = text.partition(" ")
            argument = argument.strip()
            if command in ("/exit", "/quit"):
                self._set_input("")
                self.request_exit()
                return
            if command == "/help":
                self._set_input("")
                self._post_help()
                return
            if command == "/model":
                if self._turn_running or self._stopping:
                    self._post_line(
                        "Finish or cancel the current turn before switching models.",
                        "note",
                    )
                    return  # keep the draft
                self._set_input("")
                self._open_model_flow(argument or None)
                return
            if command == "/connect":
                if self._turn_running or self._stopping:
                    self._post_line(
                        "Finish or cancel the current turn before adding a provider.",
                        "note",
                    )
                    return  # keep the draft
                self._set_input("")
                self._open_connect_flow()
                return
            if command == "/view":
                self._set_input("")
                self.toggle_final_only()
                return
            if command == "/clear":
                if self._turn_running or self._stopping or self._queue:
                    self._post_line(
                        "Stop the turn (ctrl+c) and recall queued messages (up)"
                        " before /clear.",
                        "note",
                    )
                    return  # keep the draft
                self._set_input("")
                self._clear_conversation()
                return
            self._post_line(
                f"unknown command {command!r} - /help lists commands; start"
                " the draft with '\\' to send it as plain text.",
                "error",
            )  # the draft stays for editing or literal send

        def _post_help(self) -> None:
            lines = ["commands:"]
            for cmd in CHAT_COMMANDS:
                lines.append(f"  {cmd['usage']:<14}{cmd['description']}")
            lines.extend(_key_help_lines())
            self._post_line("\n".join(lines), "note")

        def _clear_conversation(self) -> None:
            """Reset the visible transcript and the model context."""
            self._conversation.remove_children()
            self._activity.clear()
            self._turns = []
            self._active_turn = None
            self._unread = 0
            self._queue_paused = False
            # A fresh session carries the same model/thinking but an empty
            # protocol history, so the next turn really starts clean.
            self._session = self._session_factory(
                self._entry, self._tools, self._thinking
            )
            self._hist_pos = None
            self._post_line("conversation cleared - model context reset.", "note")

        # ---- command menu ---------------------------------------------------------

        def _sync_command_menu(self) -> None:
            text = self._input.text
            active = (
                text.startswith("/")
                and not text.startswith("\\")
                and "\n" not in text
            )
            if not active:
                self._close_menu()
                return
            token = text.split(" ", 1)[0]
            matches = [cmd for cmd in CHAT_COMMANDS if cmd["name"].startswith(token)]
            if not matches:
                self._close_menu()
                return
            self._menu.matches = matches
            if self._menu.index >= len(matches):
                self._menu.index = 0
            self._render_menu()

        def _render_menu(self) -> None:
            menu = self.query_one("#command-menu", Vertical)
            menu.remove_children()
            for index, cmd in enumerate(self._menu.matches):
                row = Static(
                    f"{cmd['usage']:<14}{cmd['description']}",
                    classes="cmd",
                    markup=False,
                )
                if index == self._menu.index:
                    row.add_class("cmd-sel")
                menu.mount(row)
            menu.display = True
            self._menu_open = True

        def _close_menu(self) -> None:
            if not self._menu_open:
                return
            self._menu_open = False
            self._menu.index = 0
            menu = self.query_one("#command-menu", Vertical)
            menu.remove_children()
            menu.display = False

        def _menu_move(self, delta: int) -> None:
            if not self._menu.matches:
                return
            count = len(self._menu.matches)
            self._menu.index = (self._menu.index + delta) % count
            self._render_menu()

        def _menu_confirm(self) -> None:
            text = self._input.text.strip()
            token = text.split(" ", 1)[0]
            known = {cmd["name"] for cmd in CHAT_COMMANDS}
            if token in known:
                # A complete command (possibly with an argument) wins over the
                # highlighted candidate so "/model ID" switches directly.
                self._close_menu()
                self._execute_command(text)
                return
            matches = self._menu.matches
            if matches and 0 <= self._menu.index < len(matches):
                cmd = matches[self._menu.index]
                self._close_menu()
                self._execute_command(cmd["name"])
                return
            self._close_menu()
            self._execute_command(token)

        def handle_input_up(self, box: Any) -> None:
            if self._menu_open:
                self._menu_move(-1)
                return
            if not box._at_first_display_row():
                box.action_cursor_up()  # move inside the draft first
                return
            if self._queue:
                text = self._queue.pop()
                self._refresh_queue_view()
                self._set_input(text)
                return
            if self._hist_pos is None:
                self._hist_pos = len(self._history)
                self._hist_draft = box.text
                self._hist_cursor = box.cursor_location
            if self._hist_pos > 0:
                self._hist_pos -= 1
                self._set_input(self._history[self._hist_pos])

        def handle_input_down(self, box: Any) -> None:
            if self._menu_open:
                self._menu_move(1)
                return
            if not box._at_last_display_row():
                box.action_cursor_down()
                return
            if self._hist_pos is None:
                return
            self._hist_pos += 1
            if self._hist_pos >= len(self._history):
                self._hist_pos = None
                self._set_input(self._hist_draft)
            else:
                self._set_input(self._history[self._hist_pos])

        def handle_input_tab(self, box: Any) -> bool:
            """Tab completes the highlighted candidate; without the menu it
            returns ``False`` so the TextArea inserts its indent."""
            if self._menu_open and self._menu.matches:
                cmd = self._menu.matches[self._menu.index]
                completion = cmd["name"]
                if cmd["name"] == "/model":
                    completion = "/model "  # room for an optional id
                self._set_input(completion)
                self._sync_command_menu()
                return True
            return False

        # ---- history search ---------------------------------------------------------

        def open_history_search(self) -> None:
            self.push_screen(HistorySearchScreen(self._history), self._history_picked)

        def _history_picked(self, text: str | None) -> None:
            if text is not None:
                self._set_input(text)
                self._hist_pos = None
            self._refocus_input()

        def open_key_help(self) -> None:
            self.push_screen(HelpScreen(self._session_info()), lambda _r: self._refocus_input())

        # ---- stop, exit and ctrl+c layering ------------------------------------------

        def handle_escape(self) -> None:
            self.cancel_exit_window()
            if self._menu_open:
                self._close_menu()  # keep the draft

        def handle_ctrl_c(self) -> None:
            if self._exit_window_open:
                if self._turn_running or self._stopping:
                    self._request_stop()
                self.exit()
                return
            if len(self.screen_stack) > 1:
                if isinstance(self.screen, _app_class("ProviderSetupScreen")):
                    # The /connect wizard owns its quit flow: first press
                    # prompts, second press dismisses back to the chat with
                    # nothing saved.
                    self.screen.handle_setup_ctrl_c()
                    return
                self._open_exit_window(_EXIT_CONFIRM_TEXT)
                return
            if self._turn_running or self._stopping:
                self._request_stop()
                self._open_exit_window(f"已中断本轮，{_EXIT_CONFIRM_TEXT}")
                return
            if self._menu_open:
                self._close_menu()
            draft = self._input.text
            if draft:
                self._record_history(draft)
                self._set_input("")
                self._post_line("draft cleared - up recalls it.", "note")
            self._open_exit_window(_EXIT_CONFIRM_TEXT)

        def _expire_exit_window(self) -> None:
            self._exit_window_open = False
            self._exit_prompt_text = _EXIT_CONFIRM_TEXT
            self._exit_timer = None
            self._sync_modal_exit_hint(None)
            self._update_status()

        def request_exit(self) -> None:
            """/exit and /quit: cancel a running turn first, then release."""
            self.cancel_exit_window()
            self._exit_pending = True
            if self._turn_running or self._stopping:
                self._request_stop()
                self._update_status()
            else:
                self.exit()

        def _request_stop(self) -> None:
            """Idempotent stop request; repeated ctrl+c never starts a turn."""
            if not (self._turn_running or self._stopping):
                return
            self._stopping = True
            self._queue_paused = True  # a stop also pauses the follow-up queue
            try:
                self._session.cancel()
            except Exception:  # noqa: BLE001 - cancel must never break the TUI
                pass
            self._update_status()

        def _record_history(self, text: str) -> None:
            if not text:
                return
            if self._history and self._history[-1] == text:
                return
            self._history.append(text)
            if len(self._history) > 200:
                del self._history[:-200]

        # ---- queue --------------------------------------------------------------------

        @staticmethod
        def _one_line(text: str) -> str:
            first = text.splitlines()[0] if text.splitlines() else ""
            if len(text.splitlines()) > 1 or len(first) > 60:
                first = first[:60] + "…"
            return first

        def _refresh_queue_view(self) -> None:
            view = self.query_one("#queue-view", Static)
            if not self._queue:
                view.update("")
                view.display = False
                return
            lines = [
                f"queued [{index + 1}] {self._one_line(text)}"
                for index, text in enumerate(self._queue)
            ]
            view.update("\n".join(lines))
            view.display = True

        def _maybe_start_next(self) -> None:
            if self._exit_pending:
                return
            if self._queue_paused or self._turn_running or not self._queue:
                self._update_status()
                return
            text = self._queue.pop(0)
            self._refresh_queue_view()
            self._start_turn(text)

        # ---- turn lifecycle ------------------------------------------------------------

        def _start_turn(self, text: str) -> None:
            self._turn_running = True
            self._stopping = False
            self._first_token_seen = False
            self._last_outcome = ""
            # Every user turn gets its own container: process blocks, answer
            # and outcome notes live inside it in true event order, so
            # finished turns can be collapsed as a unit.
            turn = _TurnState()
            self._turns.append(turn)
            self._active_turn = turn
            self._activity = {}
            container = Vertical(classes="turn")
            turn.container = container
            self._post_to(self._conversation, container)
            self._post_to(
                container, Static(text, classes="user-msg", markup=False)
            )
            self._update_status()
            self.run_worker(self._turn_worker(text), group="turn", exit_on_error=False)

        async def _turn_worker(self, text: str) -> None:
            from ..core.agent_loop import (
                TextDelta,
                ThinkingDelta,
                ToolCallFinished,
                ToolCallStarted,
                TurnCancelled,
                TurnFailed,
                TurnFinished,
            )
            from ..core.agent_models import read_api_key
            from ..core.logutil import log_event

            turn = self._active_turn
            log_event("agent_turn_start", model=self._entry.id)
            try:
                try:
                    api_key = read_api_key(self._entry)
                except SnowError as err:
                    self._last_outcome = "failed"
                    turn.terminal = "failed"
                    turn.terminal_code = err.code
                    self._render_error_block(turn, err.code, err.message, err.next_steps)
                    self._post_files_note(turn, ())
                    log_event(
                        "agent_turn_end",
                        model=self._entry.id,
                        outcome="failed",
                        code=err.code,
                    )
                    return
                try:
                    async for event in self._session.run_turn(text, api_key):
                        if isinstance(event, ThinkingDelta):
                            if not self._first_token_seen:
                                self._first_token_seen = True
                                self._update_status()
                            await self._append_thinking(turn, event.text)
                        elif isinstance(event, TextDelta):
                            if not self._first_token_seen:
                                self._first_token_seen = True
                                self._update_status()
                            # answer text closes the request's thinking block
                            self._close_thinking(turn)
                            await self._append_reply_text(turn, event.text)
                        elif isinstance(event, ToolCallStarted):
                            self._close_request_blocks(turn)
                            self._post_activity(turn, event)
                        elif isinstance(event, ToolCallFinished):
                            self._finish_activity(turn, event)
                        elif isinstance(event, TurnFinished):
                            self._close_thinking(turn)
                            turn.final_reply = event.reply
                            markdown = turn.markdown
                            if markdown is not None:
                                await markdown.update(event.reply)
                                turn.markdown = None
                                turn.text_parts = []
                            elif event.reply:
                                markdown = Markdown(
                                    event.reply, classes="assistant-msg"
                                )
                                markdown.display = True
                                await turn.container.mount(markdown)
                                self.call_after_refresh(self._scroll_after_post)
                            self._post_files_note(turn, event.created_files)
                            self._last_outcome = ""
                            log_event(
                                "agent_turn_end",
                                model=self._entry.id,
                                outcome="finished",
                            )
                        elif isinstance(event, TurnFailed):
                            self._last_outcome = "failed"
                            turn.terminal = "failed"
                            turn.terminal_code = event.code
                            self._queue_paused = True
                            self._abandon_activity("cancelled")
                            self._close_request_blocks(turn)
                            self._render_error_block(
                                turn, event.code, event.message, event.next_steps
                            )
                            self._post_files_note(turn, event.created_files)
                            log_event(
                                "agent_turn_end",
                                model=self._entry.id,
                                outcome="failed",
                                code=event.code,
                            )
                        elif isinstance(event, TurnCancelled):
                            self._last_outcome = "cancelled"
                            turn.terminal = "cancelled"
                            self._abandon_activity("cancelled")
                            self._close_request_blocks(turn)
                            self._post_turn_line(turn, "turn cancelled.", "note")
                            self._post_files_note(turn, event.created_files)
                            log_event(
                                "agent_turn_end",
                                model=self._entry.id,
                                outcome="cancelled",
                            )
                except Exception:  # noqa: BLE001 - the TUI must survive a broken turn
                    self._last_outcome = "failed"
                    turn.terminal = "failed"
                    self._queue_paused = True
                    self._abandon_activity("cancelled")
                    self._close_request_blocks(turn)
                    self._render_error_block(
                        turn,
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
                self._stopping = False
                self._abandon_activity("cancelled")
                self._complete_active_turn()
                self._update_status()
                # The next queued turn must start only after this worker is
                # gone, so it is scheduled instead of called inline.
                self.call_after_refresh(self._after_turn)

        def _after_turn(self) -> None:
            if self._exit_pending:
                self.exit()
                return
            if self._queue_paused:
                self._update_status()
                return
            self._maybe_start_next()

        # ---- model switching -------------------------------------------------------------

        def _open_model_flow(self, argument: str | None) -> None:
            """/model [ID]: searchable picker, or direct switch by id."""
            if argument:
                entry = next(
                    (item for item in self._entries if item.id == argument), None
                )
                if entry is None:
                    self._post_line(
                        f"/model: no model id {argument!r}; run /model without"
                        " arguments to pick from the list.",
                        "error",
                    )
                    return
                self._push_thinking_flow(entry)
                return
            self.push_screen(
                ModelPickerScreen(self._model_groups(), self._entry.id),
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
            from ..core.agent_models import thinking_choices

            choices = thinking_choices(entry)
            if not choices:
                self._switch_entry(entry, None)
                self._refocus_input()
                return
            if entry.id == self._entry.id and self._thinking is not None:
                preselect = next(
                    (
                        index + 1
                        for index, choice in enumerate(choices)
                        if choice.label == self._thinking.label
                    ),
                    0,
                )
            else:
                preselect = 0
            self.push_screen(
                ThinkingPickerScreen(entry.id, choices, preselect),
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
            from ..core.agent_models import group_by_provider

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
                _app_class("ProviderSetupScreen")(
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
            from ..core.agent_models import load_models_config

            try:
                config = load_models_config(path)
            except SnowError as err:
                self._post_line(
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
            self._post_line(note, "note")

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
                return
            except Exception:  # noqa: BLE001 - a broken switch keeps the session
                self._post_line(
                    f"Switch to {entry.id} failed; keeping {self._entry.id}.", "error"
                )
                return
            self._entry = entry
            self._thinking = thinking
            self._session = session
            self._activity.clear()
            self._update_header()
            note = f"Switched to {entry.id}."
            if thinking is not None:
                note = f"Switched to {entry.id} ({thinking.label})."
            self._post_line(note, "note")

        def _update_header(self) -> None:
            self.query_one("#header", Static).update(self.header_text())

        def action_chat_ctrl_c(self) -> None:
            self.handle_ctrl_c()

        def action_toggle_turns(self) -> None:
            self.toggle_completed_turns()

        def action_toggle_view(self) -> None:
            self.toggle_final_only()

    class ProviderSetupFlow:
        """Shared guided provider setup: provider → base URL → API key → models.

        The provider list and the per-model reasoning metadata come from
        the models.dev catalog (loaded through ``catalog_loader``); the
        model ids come from the provider's own listing endpoint (through
        ``model_lister``), with the catalog as fallback. The result is
        saved as one ``providers`` section of models.yaml via ``saver``.
        Every collaborator is injectable so the whole flow tests headless.

        Interaction contract: the provider page takes typing immediately
        (search-first focus) with up/down navigating the list without leaving
        the search box; credentials are split into two single-input steps
        (Base URL then masked API key) with enter advancing and immediately
        fetching models; selecting a model (enter or click) saves atomically
        and finishes the flow; form drafts survive going back and forth; esc
        walks back one stage (shown only when a previous stage exists); two
        consecutive ctrl+c presses quit without saving.

        Hosts: :class:`ProviderSetupApp` runs the flow as the whole
        first-run application; :class:`ProviderSetupScreen` pushes the same
        flow as a modal over the chat (``/connect``). A host supplies only
        its composition chrome and what finishing means - the App records
        ``result`` and exits, the screen dismisses with the saved path or
        ``None``, so a cancelled or failed in-chat run returns to the chat
        with the session and configuration untouched.
        """

        def _setup_flow_init(
            self,
            *,
            config_path: Path,
            catalog_loader: Callable[[], Any] = _default_catalog_loader,
            model_lister: Callable[..., Any] = _default_model_lister,
            saver: Callable[..., Any] = _default_provider_saver,
        ) -> None:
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
            self._stage = "loading"
            #: Per-provider form drafts (custom endpoint under "__custom__");
            #: the API key lives only in this in-memory draft, masked on screen.
            self._form_drafts: dict[str, dict[str, str]] = {}
            self._provider_query = ""
            self._fetch_token = 0
            self._saving = False
            self._model_labels: dict[str, str] = {}
            # unified double-ctrl+c exit confirmation
            self._exit_window_open = False
            self._exit_timer: Any = None

        def _setup_widgets(self, title: str) -> ComposeResult:
            """The composition chrome both hosts mount; ``title`` differs."""
            with Vertical(id="setup"):
                yield Static(title, classes="stage-title")
                yield Static(
                    f"Model configuration will be saved to {self._config_path}.",
                    classes="hint",
                )
                yield Vertical(id="setup-body")
                yield Static("", id="cred-status", classes="status", markup=False)
            yield Static("", id="setup-exit-status", markup=False)
            yield Footer()

        # ---- host hooks ----------------------------------------------------------

        def _flow_marshal(self, callback: Any, *args: Any) -> None:
            """Run a completion callback on the UI thread from a worker."""
            host = self if not isinstance(self, ModalScreen) else self.app
            host.call_from_thread(callback, *args)

        def _flow_cancelled(self) -> None:
            """The user quit without saving (double ctrl+c)."""
            raise NotImplementedError

        def _flow_saved(self, path: Path) -> None:
            """A provider section was saved into ``path``; finish the flow."""
            raise NotImplementedError

        def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
            if action == "wizard_back":
                return self._stage in ("custom_endpoint", "base_url", "api_key", "models")
            return True

        def on_mount(self) -> None:
            self.refresh_bindings()
            # markup=False: status lines carry error codes in [brackets] that
            # Rich markup would otherwise swallow as style tags.
            self._clear_cred_status()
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

        def _set_stage(self, stage: str) -> None:
            self._stage = stage
            self._clear_cred_status()
            self.refresh_bindings()

        def _clear_cred_status(self) -> None:
            try:
                status = self.query_one("#cred-status", Static)
            except Exception:  # noqa: BLE001 - teardown races
                return
            status.update("")
            status.display = False

        def _set_cred_status(self, text: str) -> None:
            try:
                status = self.query_one("#cred-status", Static)
            except Exception:  # noqa: BLE001 - teardown races
                return
            status.update(text)
            status.display = bool(text)

        # ---- exit confirmation ----------------------------------------------

        def _open_exit_window(self) -> None:
            if self._exit_timer is not None:
                self._exit_timer.stop()
                self._exit_timer = None
            self._exit_window_open = True
            self._exit_timer = self.set_timer(
                _EXIT_WINDOW_SECONDS, self._expire_exit_window
            )
            try:
                bar = self.query_one("#setup-exit-status", Static)
                bar.update(_EXIT_CONFIRM_TEXT)
                bar.display = True
            except Exception:  # noqa: BLE001 - teardown races
                pass

        def cancel_exit_window(self) -> None:
            if not self._exit_window_open:
                return
            self._exit_window_open = False
            if self._exit_timer is not None:
                self._exit_timer.stop()
                self._exit_timer = None
            try:
                bar = self.query_one("#setup-exit-status", Static)
                bar.update("")
                bar.display = False
            except Exception:  # noqa: BLE001 - teardown races
                pass

        def _expire_exit_window(self) -> None:
            self._exit_window_open = False
            self._exit_timer = None
            try:
                bar = self.query_one("#setup-exit-status", Static)
                bar.update("")
                bar.display = False
            except Exception:  # noqa: BLE001 - teardown races
                pass

        def action_quit_setup(self) -> None:
            if self._exit_window_open:
                self._flow_cancelled()
                return
            self._open_exit_window()

        def handle_setup_ctrl_c(self) -> None:
            """ctrl+c forwarded by a host app while this flow is on top.

            The chat app's priority ctrl+c binding fires before any screen
            binding, so it hands control over here: the first press shows
            the flow's own quit prompt, the second finishes the flow without
            saving.
            """
            self.action_quit_setup()

        def on_key(self, event: Any) -> None:
            if event.key != "ctrl+c":
                self.cancel_exit_window()
            if self._stage != "providers":
                return
            try:
                filter_input = self.query_one("#provider-filter", Input)
                option_list = self.query_one("#provider-list", OptionList)
            except Exception:  # noqa: BLE001 - stage not mounted
                return
            if self.focused is filter_input:
                if event.key == "down":
                    option_list.action_cursor_down()
                    event.stop()
                    event.prevent_default()
                elif event.key == "up":
                    option_list.action_cursor_up()
                    event.stop()
                    event.prevent_default()
                elif event.key == "pagedown":
                    option_list.action_page_down()
                    event.stop()
                    event.prevent_default()
                elif event.key == "pageup":
                    option_list.action_page_up()
                    event.stop()
                    event.prevent_default()

        def on_mouse_down(self, _event: Any) -> None:
            self.cancel_exit_window()

        # ---- catalog stage --------------------------------------------------

        @work(thread=True, exclusive=True, group="catalog")
        def _catalog_worker(self) -> None:
            try:
                catalog = self._catalog_loader()
            except SnowError as err:
                self._flow_marshal(self._catalog_failed, err)
                return
            except Exception:  # noqa: BLE001 - any loader break is a setup failure
                self._flow_marshal(
                    self._catalog_failed,
                    SnowError(
                        "provider_catalog_unavailable",
                        "The provider catalog could not be loaded.",
                        next_steps=("Retry, or configure models.yaml manually.",),
                    ),
                )
                return
            self._flow_marshal(self._catalog_loaded, catalog)

        def _catalog_loaded(self, catalog: Any) -> None:
            self._catalog = catalog
            self._providers = catalog.providers()
            self._show_providers()

        def _catalog_failed(self, err: SnowError) -> None:
            self._set_stage("loading")
            body = self._body
            status = body.query_one("#catalog-status", Static)
            status.update(self._status_line(err))
            body.mount(Button("Retry", id="retry-catalog"))

        # ---- provider stage ---------------------------------------------------

        def _show_providers(self) -> None:
            self._set_stage("providers")
            body = self._body
            body.remove_children()
            body.mount(Static("Pick a model provider", classes="stage-title"))
            body.mount(
                Static(
                    "Type to filter, ↑/↓ to highlight, enter to select."
                    " Pick 'Custom endpoint' for self-hosted vLLM, Ollama and"
                    " other OpenAI/Anthropic-compatible services.",
                    classes="hint",
                )
            )
            body.mount(
                Input(
                    placeholder="filter providers…",
                    id="provider-filter",
                    value=self._provider_query,
                )
            )
            status = Static("", id="provider-status", markup=False)
            body.mount(status)
            option_list = OptionList(id="provider-list")
            self._add_provider_options(option_list, self._provider_query)
            body.mount(option_list)
            self._highlight_provider_choice(option_list)
            self._update_provider_status(option_list, self._provider_query)
            self.call_after_refresh(self.query_one("#provider-filter", Input).focus)

        @staticmethod
        def _custom_matches(needle: str) -> bool:
            if not needle:
                return True
            if needle in _CUSTOM_PROVIDER_LABEL.lower():
                return True
            return any(needle in kw for kw in _CUSTOM_PROVIDER_KEYWORDS)

        def _add_provider_options(self, option_list: OptionList, query: str) -> None:
            needle = query.strip().lower()
            if not needle:
                option_list.add_option(Option(_CUSTOM_PROVIDER_LABEL, id="__custom__"))
            shown = 0
            for provider in self._providers:
                if shown >= 300:
                    break
                label = f"{provider.name} ({provider.id})"
                if needle and needle not in label.lower():
                    continue
                option_list.add_option(Option(label, id=provider.id))
                shown += 1
            if needle and self._custom_matches(needle):
                option_list.add_option(Option(_CUSTOM_PROVIDER_LABEL, id="__custom__"))

        def _rebuild_provider_options(self, query: str) -> None:
            try:
                option_list = self.query_one("#provider-list", OptionList)
            except Exception:  # noqa: BLE001 - stage left meanwhile
                return
            option_list.clear_options()
            self._add_provider_options(option_list, query)
            self._highlight_provider_choice(option_list)
            self._update_provider_status(option_list, query)

        def _highlight_provider_choice(self, option_list: OptionList) -> None:
            """Highlight the first available option, or None when empty."""
            if not option_list.option_count:
                option_list.highlighted = None
                return
            option_list.highlighted = 0

        def _update_provider_status(self, option_list: OptionList, query: str) -> None:
            try:
                status = self.query_one("#provider-status", Static)
            except Exception:  # noqa: BLE001 - stage not mounted
                return
            count = option_list.option_count
            if count:
                status.update(f"{count} options")
            else:
                status.update(
                    f"no provider matches {query.strip()!r} — clear filter to"
                    " pick Custom endpoint"
                )

        def _select_highlighted_provider(self) -> None:
            try:
                option_list = self.query_one("#provider-list", OptionList)
            except Exception:  # noqa: BLE001 - stage not mounted
                return
            highlighted = option_list.highlighted
            if highlighted is None or option_list.option_count == 0:
                return
            option = option_list.get_option_at_index(highlighted)
            if option.disabled or option.id is None:
                return
            self._choose_provider(option.id)

        def _choose_provider(self, option_id: str) -> None:
            if option_id == "__custom__":
                self._provider = None
                self._show_custom_endpoint()
            else:
                self._provider = next(
                    (item for item in self._providers if item.id == option_id), None
                )
                if self._provider is None:
                    return
                self._show_base_url()

        # ---- credentials stages (split single-input steps) --------------------

        @property
        def _provider_key(self) -> str:
            return "__custom__" if self._provider is None else str(self._provider.id)

        def _provider_draft(self) -> dict[str, str]:
            return self._form_drafts.setdefault(self._provider_key, {})

        def _capture_current_stage_draft(self) -> None:
            """Snapshot the currently mounted credential field into the draft."""
            draft = self._provider_draft()
            if self._stage == "custom_endpoint":
                try:
                    draft["custom_id"] = self._input_value("custom-id")
                except Exception:  # noqa: BLE001
                    pass
                try:
                    draft["protocol"] = str(
                        self.query_one("#custom-protocol", Select).value
                    )
                except Exception:  # noqa: BLE001
                    draft.setdefault("protocol", "openai")
            elif self._stage == "base_url":
                try:
                    draft["base_url"] = self._input_value("base-url")
                except Exception:  # noqa: BLE001
                    pass
            elif self._stage == "api_key":
                try:
                    draft["api_key"] = self._input_value("api-key")
                except Exception:  # noqa: BLE001
                    pass

        def _show_custom_endpoint(self) -> None:
            self._set_stage("custom_endpoint")
            body = self._body
            body.remove_children()
            draft = self._provider_draft()
            body.mount(Static("Custom endpoint", classes="stage-title"))
            body.mount(
                Static(
                    "Choose a provider id (slug) and protocol; press enter to"
                    " continue to Base URL (esc goes back).",
                    classes="hint",
                )
            )
            body.mount(
                Input(
                    placeholder="provider id, e.g. my-vllm",
                    id="custom-id",
                    value=draft.get("custom_id", ""),
                )
            )
            body.mount(
                Select(
                    [("openai", "openai"), ("anthropic", "anthropic")],
                    value=draft.get("protocol", "openai"),
                    allow_blank=False,
                    id="custom-protocol",
                )
            )
            body.mount(Button("Continue", id="custom-next", variant="primary"))
            self.call_after_refresh(self.query_one("#custom-id", Input).focus)

        def _submit_custom_endpoint(self) -> None:
            provider_id = self._input_value("custom-id")
            if not provider_id or _PROVIDER_ID_RE.match(provider_id) is None:
                self._report_invalid_provider_id()
                return
            self._capture_current_stage_draft()
            self._show_base_url()

        def _show_base_url(self) -> None:
            self._set_stage("base_url")
            body = self._body
            body.remove_children()
            draft = self._provider_draft()
            if self._provider is None:
                custom_id = draft.get("custom_id", "")
                protocol = draft.get("protocol", "openai")
                body.mount(
                    Static(f"Custom endpoint: {custom_id}", classes="stage-title")
                )
                body.mount(Static(f"protocol: {protocol}", classes="hint"))
                body.mount(
                    Static(
                        "Step 1/2: Enter the endpoint Base URL, then press"
                        " enter (esc goes back).",
                        classes="hint",
                    )
                )
                base_prefill = draft.get("base_url", "")
            else:
                provider = self._provider
                body.mount(
                    Static(
                        f"Provider: {provider.name} ({provider.id})",
                        classes="stage-title",
                    )
                )
                body.mount(Static(f"protocol: {provider.protocol}", classes="hint"))
                body.mount(
                    Static(
                        "Step 1/2: Base URL (press enter to use the catalog"
                        " default or edit it; esc goes back).",
                        classes="hint",
                    )
                )
                base_prefill = draft.get("base_url", "") or provider.api_base
            body.mount(
                Input(value=base_prefill, placeholder="https://…/v1", id="base-url")
            )
            self.call_after_refresh(self.query_one("#base-url", Input).focus)

        def _submit_base_url(self) -> None:
            base_url = self._input_value("base-url")
            problem = self._base_url_problem(base_url)
            if problem is not None:
                self._report_base_url_error(problem)
                return
            self._provider_draft()["base_url"] = base_url
            self._show_api_key()

        def _show_api_key(self) -> None:
            self._set_stage("api_key")
            body = self._body
            body.remove_children()
            draft = self._provider_draft()
            if self._provider is None:
                custom_id = draft.get("custom_id", "")
                protocol = draft.get("protocol", "openai")
                body.mount(
                    Static(f"Custom endpoint: {custom_id}", classes="stage-title")
                )
                body.mount(
                    Static(
                        f"protocol: {protocol}  ·  base URL: {draft.get('base_url', '')}",
                        classes="hint",
                        markup=False,
                    )
                )
            else:
                provider = self._provider
                body.mount(
                    Static(
                        f"Provider: {provider.name} ({provider.id})",
                        classes="stage-title",
                    )
                )
                body.mount(
                    Static(
                        f"protocol: {provider.protocol}  ·  base URL:"
                        f" {draft.get('base_url') or provider.api_base}",
                        classes="hint",
                        markup=False,
                    )
                )
                if provider.env_var:
                    body.mount(
                        Static(
                            f"The provider documents the key environment"
                            f" variable {provider.env_var}.",
                            classes="hint",
                        )
                    )
            body.mount(
                Static(
                    "Step 2/2: Paste or type the API key, then press enter to"
                    " load models (esc edits Base URL).",
                    classes="hint",
                )
            )
            body.mount(
                Input(
                    password=True,
                    placeholder="API key",
                    id="api-key",
                    value=draft.get("api_key", ""),
                )
            )
            self.call_after_refresh(self.query_one("#api-key", Input).focus)

        # ---- model stage ------------------------------------------------------

        def _show_models(self, models: list[Any]) -> None:
            self._set_stage("models")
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
            self._model_labels = {}
            for model in models:
                label = model.id + ("  · thinking" if model.reasoning else "")
                self._model_labels[model.id] = label
                option_list.add_option(Option(label, id=model.id))
            body.mount(option_list)
            if option_list.option_count:
                option_list.highlighted = 0
            body.mount(
                Static(
                    "↑/↓ to browse - enter or click a model to save and start"
                    " chatting; esc goes back.",
                    id="save-status",
                    classes="status",
                    markup=False,
                )
            )
            self.call_after_refresh(option_list.focus)

        def _choose_model(self, model_id: str) -> None:
            if self._saving:
                return
            self._chosen_model = model_id
            try:
                option_list = self.query_one("#model-list", OptionList)
                for index in range(option_list.option_count):
                    option = option_list.get_option_at_index(index)
                    if option.id is None:
                        continue
                    label = self._model_labels.get(option.id, option.id)
                    option_list.replace_option_prompt(
                        option.id, ("● " if option.id == model_id else "  ") + label
                    )
            except Exception:  # noqa: BLE001 - stage not mounted yet
                pass
            self._save()

        # ---- widget events ------------------------------------------------------

        def on_input_changed(self, event: Input.Changed) -> None:
            self.cancel_exit_window()
            if event.input.id != "provider-filter":
                return
            self._provider_query = event.value
            self._rebuild_provider_options(event.value)

        def on_input_submitted(self, event: Input.Submitted) -> None:
            self.cancel_exit_window()
            input_id = event.input.id
            if input_id == "provider-filter":
                self._select_highlighted_provider()
            elif input_id == "custom-id":
                self._submit_custom_endpoint()
            elif input_id == "base-url":
                self._submit_base_url()
            elif input_id == "api-key":
                self._start_fetch()

        def _focus_or_report(self, selector: str) -> None:
            try:
                self.query_one(selector, Input).focus()
            except Exception:  # noqa: BLE001 - stage not mounted
                pass

        @staticmethod
        def _base_url_problem(base_url: str) -> str | None:
            from ..core.agent_models import _base_url_problem

            if not base_url:
                return "must start with https:// (or http:// for loopback hosts)"
            return _base_url_problem(base_url)

        def _report_invalid_provider_id(self) -> None:
            self._set_cred_status(
                "error[invalid_provider_id]: the provider id must be a short slug"
                " (letters, digits, '.', '_' or '-')."
            )
            self._focus_or_report("#custom-id")

        def _report_base_url_error(self, problem: str) -> None:
            self._set_cred_status(f"error[invalid_base_url]: the base URL {problem}.")
            self._focus_or_report("#base-url")

        def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
            self.cancel_exit_window()
            if event.option_list.id == "provider-list":
                if event.option.id:
                    self._choose_provider(event.option.id)
            elif event.option_list.id == "model-list" and event.option.id:
                self._choose_model(event.option.id)

        def on_button_pressed(self, event: Button.Pressed) -> None:
            self.cancel_exit_window()
            if event.button.id == "retry-catalog":
                status = self._body.query_one("#catalog-status", Static)
                status.update("Loading the provider catalog (models.dev)…")
                self._catalog_worker()
            elif event.button.id == "custom-next":
                self._submit_custom_endpoint()

        def action_wizard_back(self) -> None:
            """Esc walks one stage back; root stages disable this action."""
            self.cancel_exit_window()
            if self._stage == "models":
                self._show_api_key()
            elif self._stage == "api_key":
                self._capture_current_stage_draft()
                self._fetch_token += 1  # discard any in-flight fetch result
                self._show_base_url()
            elif self._stage == "base_url":
                self._capture_current_stage_draft()
                if self._provider is None:
                    self._show_custom_endpoint()
                else:
                    self._show_providers()
            elif self._stage == "custom_endpoint":
                self._capture_current_stage_draft()
                self._show_providers()

        # ---- flow helpers -------------------------------------------------------

        def _input_value(self, widget_id: str) -> str:
            try:
                return self.query_one(f"#{widget_id}", Input).value.strip()
            except Exception:  # noqa: BLE001 - stage not mounted
                return ""

        def _current_protocol(self) -> str:
            if self._provider is not None:
                return self._provider.protocol
            return self._provider_draft().get("protocol", "openai")

        def _current_provider_id(self) -> str:
            if self._provider is not None:
                return self._provider.id
            return self._provider_draft().get("custom_id", "")

        def _start_fetch(self) -> None:
            draft = self._provider_draft()
            provider_id = self._current_provider_id()
            base_url = (
                draft.get("base_url")
                or (self._provider.api_base if self._provider is not None else "")
            ).strip()
            api_key = self._input_value("api-key")
            if self._provider is None and (
                not provider_id or _PROVIDER_ID_RE.match(provider_id) is None
            ):
                self._show_custom_endpoint()
                self._report_invalid_provider_id()
                return
            problem = self._base_url_problem(base_url)
            if problem is not None:
                self._show_base_url()
                self._report_base_url_error(problem)
                return
            if not api_key:
                self._set_cred_status(
                    "error[missing_api_key]: enter the API key before fetching"
                    " models."
                )
                self._focus_or_report("#api-key")
                return
            draft["api_key"] = api_key
            draft["base_url"] = base_url
            self._pending = {
                "provider_id": provider_id,
                "protocol": self._current_protocol(),
                "base_url": base_url,
                "api_key": api_key,
            }
            self._fetch_token += 1
            self._fetch_models_worker(self._fetch_token)

        @work(exclusive=True, group="models")
        async def _fetch_models_worker(self, token: int) -> None:
            pending = self._pending
            if pending is None:
                return
            catalog_models: list[Any] = []
            if self._provider is not None:
                catalog_models = list(self._catalog.models_for(self._provider.id))
            self._set_cred_status("Fetching models from the provider…")
            try:
                models = await self._model_lister(
                    protocol=pending["protocol"],
                    base_url=pending["base_url"],
                    api_key=pending["api_key"],
                    catalog_models=catalog_models,
                )
            except SnowError as err:
                self._fetch_report(token, self._status_line(err))
                return
            except Exception:  # noqa: BLE001 - the wizard must survive any fetch error
                self._fetch_report(
                    token,
                    "error[model_request_failed]: the fetch failed unexpectedly;"
                    " check the base URL and key, then retry.",
                )
                return
            if not models:
                self._fetch_report(
                    token,
                    "error[model_list_empty]: the endpoint returned no models;"
                    " check the base URL and key, then retry.",
                )
                return
            # A late result must not pull the user back to the model stage if
            # they walked away while the request was in flight.
            if token != self._fetch_token or self._stage != "api_key":
                return
            self._discovered = list(models)
            self._chosen_model = None
            self._show_models(self._discovered)

        def _fetch_report(self, token: int, message: str) -> None:
            """Report a fetch failure only if the API key page is current."""
            if token != self._fetch_token or self._stage != "api_key":
                return
            self._set_cred_status(message)

        def _save(self) -> None:
            if self._saving:
                return  # a save is already in flight
            if not self._chosen_model or not self._discovered or not self._pending:
                return
            self._saving = True
            try:
                status = self.query_one("#save-status", Static)
                status.update("Saving configuration…")
            except Exception:  # noqa: BLE001 - stage not mounted
                pass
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
                        {
                            "reasoning_options": [
                                dict(option) for option in model.reasoning_options
                            ]
                        }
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
                self._flow_marshal(self._save_failed, self._status_line(err))
                return
            except Exception:  # noqa: BLE001 - surface as a retryable save failure
                self._flow_marshal(
                    self._save_failed,
                    "error[model_config_invalid]: saving failed unexpectedly; retry"
                    " or configure models.yaml manually.",
                )
                return
            self._flow_marshal(self._saved, path)

        def _save_failed(self, message: str) -> None:
            self._saving = False
            try:
                self.query_one("#save-status", Static).update(message)
            except Exception:  # noqa: BLE001 - stage not mounted
                pass

        def _saved(self, path: Path) -> None:
            self._flow_saved(path)

    class ProviderSetupApp(ProviderSetupFlow, App[None]):
        """Guided first-run provider setup, hosted as the whole application.

        First run only: with no usable models.yaml, ``launch`` opens this
        app before the chat starts. Saving sets ``result`` to the written
        path and exits; quitting without saving keeps ``result`` ``None``
        and the caller treats it as cancelled (exit code 0).
        """

        def get_driver_class(self) -> type:
            # Same end-of-input exit and IME/Kitty handling as the chat screen.
            if sys.platform == "win32":
                return super().get_driver_class()
            return EofAwareLinuxDriver

        CSS = _setup_flow_css("ProviderSetupApp")

        BINDINGS = [
            Binding("ctrl+c", "quit_setup", "Quit", show=True, priority=True),
            Binding("escape", "wizard_back", "Back", show=True),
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
            self._setup_flow_init(
                config_path=config_path,
                catalog_loader=catalog_loader,
                model_lister=model_lister,
                saver=saver,
            )
            #: The saved models.yaml path after a successful save.
            self.result: Path | None = None

        def compose(self) -> ComposeResult:
            yield from self._setup_widgets("Welcome to the snow-agent assistant.")

        def _flow_cancelled(self) -> None:
            self.exit()

        def _flow_saved(self, path: Path) -> None:
            self.result = path
            self.exit()

    class ProviderSetupScreen(ProviderSetupFlow, ModalScreen[Path | None]):
        """The guided setup pushed as a modal over the chat (``/connect``).

        Dismisses with the saved models.yaml path, or ``None`` when the user
        quits (two ctrl+c presses) or backs out after an error: in both
        cases the chat session, the conversation and the existing
        configuration stay untouched. ctrl+c is routed here by the host
        chat app, which keeps its own exit-window contract for the other
        modal screens; the API key input is masked and its value lives only
        in the flow's in-memory draft until it is written into models.yaml.
        """

        CSS = _setup_flow_css("ProviderSetupScreen")

        BINDINGS = [
            Binding("escape", "wizard_back", "Back", show=True),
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
            self._setup_flow_init(
                config_path=config_path,
                catalog_loader=catalog_loader,
                model_lister=model_lister,
                saver=saver,
            )

        def compose(self) -> ComposeResult:
            yield from self._setup_widgets("Add a model provider")

        def _flow_cancelled(self) -> None:
            self.dismiss(None)

        def _flow_saved(self, path: Path) -> None:
            self.dismiss(path)

    globals()["AgentTuiApp"] = AgentTuiApp
    globals()["ProviderSetupApp"] = ProviderSetupApp
    globals()["ProviderSetupScreen"] = ProviderSetupScreen
    globals()["ImeAwareXTermParser"] = ImeAwareXTermParser
    _APP_LOADED = True
