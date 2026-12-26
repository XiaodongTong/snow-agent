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


def _should_follow_exit_cwd(
    started_cwd: Path,
    final_cwd: Path,
    final_worktree: Any,
) -> bool:
    """Only inject ``cd`` for an existing, non-managed directory different from start."""
    if final_worktree is not None:
        return False
    if not final_cwd.is_dir():
        return False
    from ..core.agent_worktree import is_managed_worktree_path

    if is_managed_worktree_path(final_cwd):
        return False
    try:
        return final_cwd.resolve() != started_cwd.resolve()
    except OSError:
        return final_cwd != started_cwd


def launch(
    argv: list[str],
    config_path: str | None = None,
    model_id: str | None = None,
    cwd: str | None = None,
    *,
    session_id: str | None = None,
    continue_latest: bool = False,
    worktree: str | None = None,
    worktree_base: str | None = None,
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

    from ..core.services.agent_worktrees import (
        resolve_startup_worktree,
        validate_worktree_options,
    )

    try:
        validate_worktree_options(
            worktree=worktree,
            worktree_base=worktree_base,
            session_id=session_id,
        )
    except SnowError as err:
        _print_structured_error(err)
        return 1

    if session_id and not continue_latest:
        from ..core.agent_live import attach

        try:
            if connection := attach(session_id):
                try:
                    return _attached_chat(connection, cwd, model_id)
                finally:
                    connection.close()
        except SnowError as err:
            _print_structured_error(err)
            return 1

    started_cwd = Path(cwd or os.getcwd()).resolve()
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
        effective_cwd, ensured = resolve_startup_worktree(
            cwd=cwd,
            worktree=worktree,
            worktree_base=worktree_base,
            session_id=session_id,
            continue_latest=continue_latest,
        )
        runtime = AgentRuntime.open(
            RuntimeSpec(
                capabilities=INTERACTIVE_CAPABILITIES,
                config=config,
                model_id=model_id,
                cwd=effective_cwd,
                session_id=session_id,
                continue_latest=continue_latest,
                worktree=ensured.context if ensured is not None else None,
            )
        )
    except SnowError as err:
        _print_structured_error(err)
        return 1

    try:
        from .agent_tui.chat_app import AgentTuiApp

        app = AgentTuiApp(runtime=runtime)
        # Inline mode: the transcript prints into the terminal's normal buffer
        # (native scrollback) and only a small live region belongs to the app.
        # Mouse tracking stays off so the wheel scrolls the terminal itself
        # and drags keep selecting text.
        app.run(inline=True, mouse=False)
        final_cwd = runtime.cwd
        final_worktree = getattr(runtime, "worktree", None)
    finally:
        # Idempotent: guarantees lock and tool cleanup even if startup failed
        # before the app mounted.
        runtime.close_sync()
    # Last step before the process returns: the input thread is gone and the
    # terminal restored, so the typed command waits for the shell outside.
    if _should_follow_exit_cwd(started_cwd, final_cwd, final_worktree):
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

def _attached_chat(connection: Any, cwd: str | None, model: str | None) -> int:
    from ..core.agent_runtime import AgentRuntime, RuntimeSpec
    from .agent_tui.chat_app import AgentTuiApp

    snapshot = connection.snapshot
    if cwd is not None and Path(cwd).resolve() != Path(snapshot["cwd"]):
        raise SnowError("session_cwd_mismatch", "The live chat belongs to another workspace.")
    if model and model != snapshot["model_id"]:
        raise SnowError("invalid_arguments", "A live chat already has a selected model.")
    # Supply the inline shell's local presentation dependencies without
    # opening the host's session or taking a second persistence lock.
    shell = AgentRuntime.open(RuntimeSpec(
        use_persistence=False, config_path=snapshot["config"], model_id=snapshot["model_id"],
        cwd=snapshot["cwd"],
    ))
    try:
        AgentTuiApp(runtime=shell, attachment=connection).run(inline=True, mouse=False)
    finally:
        shell.close_sync()
    return 0
