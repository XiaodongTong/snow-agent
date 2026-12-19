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
                    "Run 'snow-agent agent run PROMPT [--json]' for"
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

    from ..core.agent_runtime import INTERACTIVE_CAPABILITIES, AgentRuntime, RuntimeSpec

    try:
        runtime = AgentRuntime.open(
            RuntimeSpec(
                capabilities=INTERACTIVE_CAPABILITIES,
                config=config,
                model_id=model_id,
                cwd=cwd,
                session_id=session_id,
                continue_latest=continue_latest,
            )
        )
    except SnowError as err:
        _print_structured_error(err)
        return 1

    started_cwd = runtime.cwd
    try:
        from .agent_tui.chat_app import AgentTuiApp

        app = AgentTuiApp(runtime=runtime)
        # Inline mode: the transcript prints into the terminal's normal buffer
        # (native scrollback) and only a small live region belongs to the app.
        # Mouse tracking stays off so the wheel scrolls the terminal itself
        # and drags keep selecting text.
        app.run(inline=True, mouse=False)
        final_cwd = runtime.cwd
    finally:
        # Idempotent: guarantees lock and tool cleanup even if startup failed
        # before the app mounted.
        runtime.close_sync()
    # Last step before the process returns: the input thread is gone and the
    # terminal restored, so the typed command waits for the shell outside.
    from ..core.exit_cwd import follow_exit_cwd

    follow_exit_cwd(started_cwd, final_cwd)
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
    from .agent_tui.setup_app import ProviderSetupApp

    app = ProviderSetupApp(config_path=Path(raw))
    app.run()
    result = getattr(app, "result", None)
    return result if isinstance(result, Path) else None
