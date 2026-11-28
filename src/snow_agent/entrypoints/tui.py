"""TTY entry point for the interactive agent and its first-run setup."""

from __future__ import annotations

import os
import sys
from importlib import import_module
from pathlib import Path
from typing import Any

from ..core.errors import SnowError

_LAZY_EXPORTS = {
    "AgentTuiApp": ".agent_tui.chat_app",
    "ProviderSetupApp": ".agent_tui.setup_hosts",
    "ProviderSetupScreen": ".agent_tui.setup_hosts",
}


def __getattr__(name: str) -> Any:
    module = _LAZY_EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module, __package__), name)
    globals()[name] = value
    return value


def _default_session_factory(
    entry: Any, tools: Any, thinking: Any = None, primer: str | None = None
) -> Any:
    """Build the real AgentSession; tests inject their own factory instead."""
    from ..core.agent_loop import AgentSession

    return AgentSession(entry, tools, thinking=thinking, primer=primer)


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
    from ..core.agent_capability_tools import AgentTools
    from ..core.search_config import sensitive_search_paths
    from ..core.services import ServiceSnowOps

    try:
        # Every configured key file is protected for the whole session, so a
        # later model switch cannot expose another entry's key material.
        # Inline provider keys live inside models.yaml itself, so those
        # entries point at the document and protect it too. The search
        # credentials (key files, and search.yaml once it holds a key) join
        # the same set.
        tools = AgentTools(
            workspace,
            sensitive_paths=[
                *(item.api_key_path for item in config.entries),
                *sensitive_search_paths(),
            ],
            snow_ops=ServiceSnowOps(),
        )
    except SnowError as err:
        _print_structured_error(err)
        return 1
    # The skills/capability primer is fixed for this launch: rebuilt on /clear,
    # preserved across model switches through the session history.
    primer = tools.primer()

    def session_factory(entry: Any, tools: Any, thinking: Any = None) -> Any:
        return _default_session_factory(entry, tools, thinking, primer=primer)

    from .agent_tui.chat_app import AgentTuiApp

    app = AgentTuiApp(
        entries=config.entries,
        entry=entry,
        tools=tools,
        workspace=tools.root,
        session_factory=session_factory,
        config_path=config.config_path,
    )
    # Inline mode: the transcript prints into the terminal's normal buffer
    # (native scrollback) and only a small live region belongs to the app.
    # Mouse tracking stays off so the wheel scrolls the terminal itself.
    app.run(inline=True, mouse=False)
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
    from .agent_tui.setup_hosts import ProviderSetupApp

    app = ProviderSetupApp(config_path=Path(raw))
    app.run()
    result = getattr(app, "result", None)
    return result if isinstance(result, Path) else None
