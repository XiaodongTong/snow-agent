"""TTY entry point for the interactive agent and its first-run setup."""

from __future__ import annotations

import sys
from importlib import import_module
from pathlib import Path
from typing import Any

from ..core.errors import SnowError

_LAZY_EXPORTS = {
    "AgentTuiApp": ".agent_tui.chat_app",
    "ProviderSetupApp": ".agent_tui.setup_app",
    "ProviderSetupScreen": ".agent_tui.setup_screen",
}


def __getattr__(name: str) -> Any:
    module = _LAZY_EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module, __package__), name)
    globals()[name] = value
    return value


def _default_session_factory(
    entry: Any,
    tools: Any,
    thinking: Any = None,
    primer: str | None = None,
    initial_history: Any = (),
    session_id: str | None = None,
) -> Any:
    """Build the real AgentSession; tests inject their own factory instead."""
    from ..core.agent_loop import AgentSession
    from ..core.agent_prompt import DEFAULT_SYSTEM_PROMPT
    from ..core.agent_rules import chat_rules

    return AgentSession(
        entry,
        tools,
        thinking=thinking,
        primer=primer,
        rule_loader=lambda: chat_rules(tools.root),
        initial_history=initial_history,
        session_id=session_id,
        system_prompt=DEFAULT_SYSTEM_PROMPT,
    )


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
    *,
    session_id: str | None = None,
    continue_latest: bool = False,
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
    from ..core.agent_models import load_models_config

    try:
        config = load_models_config(config_path)
    except SnowError as err:
        if err.code in ("model_config_missing", "model_config_empty"):
            saved_path = _run_provider_setup(err)
            if saved_path is None:
                return 0
            try:
                config = load_models_config(saved_path)
            except SnowError as reload_err:
                _print_structured_error(reload_err)
                return 1
        else:
            _print_structured_error(err)
            return 1
    from ..core.agent_capability_tools import AgentTools
    from ..core.agent_sessions import open_or_resume_session

    try:
        opened = open_or_resume_session(
            config=config,
            model_id=model_id,
            cwd=cwd,
            session_id=session_id,
            continue_latest=continue_latest,
            mode="chat",
        )
    except SnowError as err:
        _print_structured_error(err)
        return 1
    controller = opened.controller
    try:
        try:
            tools = AgentTools(Path(opened.cwd), model_config_path=config.config_path)
        except SnowError as err:
            _print_structured_error(err)
            return 1

        def session_factory(
            entry: Any, tools: Any, thinking: Any = None, initial_history: Any = (),
            session_id: str | None = None,
        ) -> Any:
            # A fresh primer on every (re)build: restored sessions pick up
            # the workspace's current skills, and no primer is ever persisted.
            return _default_session_factory(
                entry,
                tools,
                thinking,
                primer=tools.primer(),
                initial_history=initial_history,
                session_id=session_id,
            )

        from .agent_tui.chat_app import AgentTuiApp

        app = AgentTuiApp(
            entries=config.entries,
            entry=opened.entry,
            tools=tools,
            workspace=tools.root,
            session_factory=session_factory,
            thinking=opened.thinking,
            config_path=config.config_path,
            persistence=controller,
            initial_history=opened.messages,
            initial_turns=opened.turns,
            total_turns=opened.total_turns,
            startup_notes=opened.notes,
            default_model_id=config.default_id,
        )
        # Inline mode: the transcript prints into the terminal's normal buffer
        # (native scrollback) and only a small live region belongs to the app.
        # Mouse tracking stays off so the wheel scrolls the terminal itself
        # and drags keep selecting text.
        try:
            app.run(inline=True, mouse=False)
            code = getattr(app, "return_code", 0)
            return code if isinstance(code, int) else 0
        finally:
            controller.close()
    finally:
        # Idempotent: covers failures before the app ran (tool construction,
        # factory wiring) so a resumed session's lock is never left held.
        controller.close()


def _run_provider_setup(err: SnowError) -> Path | None:
    """Run the guided provider setup; returns the saved config path.

    ``None`` means the user quit without saving (exit code 0, like the
    former static setup notice).
    """
    raw = err.details.get("config_path")
    if not isinstance(raw, str) or not raw:
        _print_structured_error(err)
        return None
    from .agent_tui.setup_app import ProviderSetupApp

    app = ProviderSetupApp(config_path=Path(raw))
    app.run()
    result = getattr(app, "result", None)
    return result if isinstance(result, Path) else None
