"""CLI handlers for the built-in agent's model and launch commands:
``agent providers/setup/models`` and ``agent chat/run``. The sibling modules
own the rest of the family: ``agent_goal.py`` (``run --goal``),
``agent_search.py`` and ``agent_sessions.py``."""

from __future__ import annotations

import math
import sys
from collections.abc import Callable

from ..core import services
from ..core.errors import SnowError
from ..core.util import parse_duration
from .agent_search import read_secret_stdin as _read_secret_stdin
from .parser import ParsedInvocation
from .render import emit_json, stdout_is_tty, success_envelope


def _cmd_agent_providers(parsed: ParsedInvocation) -> int:
    result = services.agent_list_providers(
        filter_query=parsed.options.get("--filter"),
        refresh=bool(parsed.options.get("--refresh")),
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    providers = result["providers"]
    if not providers:
        print("No matching providers found.")
        return 0
    print(f"Catalog providers ({result['count']}):")
    for item in providers:
        env_note = f"  env: {item['env_var']}" if item.get("env_var") else ""
        print(
            f"  {item['id']}  {item['name']}"
            f"  protocol: {item['protocol']}  base_url: {item['api_base']}{env_note}"
        )
    print("  next: snow-agent agent setup --provider ID --api-key-stdin")
    return 0


def _cmd_agent_setup(parsed: ParsedInvocation) -> int:
    key_file = parsed.options.get("--api-key-file")
    wants_stdin = bool(parsed.options.get("--api-key-stdin"))
    if wants_stdin and key_file is not None:
        raise SnowError(
            "invalid_arguments",
            "Specify either --api-key-stdin or --api-key-file, not both.",
            next_steps=(
                "Pipe the key on standard input with --api-key-stdin,"
                " or pass --api-key-file PATH.",
            ),
        )
    stdin_key = _read_secret_stdin() if (wants_stdin or key_file is None) else None
    result = services.agent_setup_provider(
        provider_id=str(parsed.options["--provider"]),
        base_url=parsed.options.get("--base-url"),
        protocol=parsed.options.get("--protocol"),
        name=parsed.options.get("--name"),
        default_model=parsed.options.get("--default-model"),
        config_path=parsed.options.get("--config"),
        api_key_stdin=stdin_key,
        api_key_file=str(key_file) if key_file is not None else None,
        dry_run=bool(parsed.options.get("--dry-run")),
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    provider = result["provider"]
    models = result["models"]
    if result["saved"]:
        print(
            f"Saved provider '{provider['id']}' ({len(models)} models,"
            f" source: {result['source']}) to {result['config_path']}."
        )
        print(f"  default_model: {result['default_model']}")
    else:
        print(
            f"Discovered {len(models)} models for provider '{provider['id']}'"
            f" (source: {result['source']}, dry-run):"
        )
    for model in models:
        marker = "  · thinking" if model["reasoning"] else ""
        default_tag = (
            "  [default]" if model["selection_id"] == result["default_model"] else ""
        )
        print(f"  {model['selection_id']}{marker}{default_tag}")
    print("  next: snow-agent agent models")
    return 0


def _cmd_agent_models(parsed: ParsedInvocation) -> int:
    result = services.agent_list_models(parsed.options.get("--config"))
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    print(f"Model configs ({result['config_path']}):")
    for model in result["models"]:
        marker = "  [default]" if model["default"] else ""
        if model["reasoning_levels"]:
            marker += "  reasoning: " + "|".join(model["reasoning_levels"])
            if model.get("reasoning_unverified"):
                marker += " (unverified)"
        if model["default_reasoning"]:
            marker += f" (default {model['default_reasoning']})"
        print(
            f"  {model['id']}  provider: {model['provider']}"
            f"  protocol: {model['protocol']}  model: {model['model']}{marker}"
        )
    return 0


def _cmd_agent_chat(parsed: ParsedInvocation) -> int:
    if parsed.options.get("--json") or parsed.options.get("--no-input") or not stdout_is_tty():
        raise SnowError(
            "agent_chat_not_interactive",
            "'agent chat' opens an interactive TUI and needs an interactive terminal.",
            next_steps=(
                "Run 'snow-agent agent run PROMPT [--json]' for"
                " non-interactive one-shot tasks.",
            ),
        )
    # The interactive chat is a frontend of its own: the CLI hands off to it
    # directly instead of core reaching up into the entrypoints.
    from ..entrypoints import tui

    return tui.launch(
        [],
        config_path=parsed.options.get("--config"),
        model_id=parsed.options.get("--model"),
        cwd=parsed.options.get("--cwd"),
        session_id=parsed.options.get("--session"),
        continue_latest=bool(parsed.options.get("--continue")),
        worktree=parsed.options.get("--worktree"),
        worktree_base=parsed.options.get("--worktree-base"),
    )


def _run_prompt(parsed: ParsedInvocation) -> str | None:
    """An explicit prompt takes precedence over redirected stdin."""
    prompt = parsed.arguments.get("PROMPT")
    if parsed.target_argv:
        if prompt is not None or len(parsed.target_argv) != 1:
            raise SnowError(
                "unexpected_argument", "Expected a single prompt.",
                next_steps=("Quote the whole prompt as one argument.",),
            )
        return parsed.target_argv[0]
    if prompt is not None:
        return str(prompt)

    stream = sys.stdin
    try:
        if stream is None or stream.isatty():
            return None
        # Decode redirected bytes strictly, including on surrogateescape terminals.
        buffer = getattr(stream, "buffer", None)
        text = buffer.read().decode("utf-8") if buffer is not None else stream.read()
        return text or None
    except (OSError, ValueError) as err:
        raise SnowError(
            "invalid_task_input", "Cannot read the prompt from standard input.",
            next_steps=("Pipe UTF-8 text or pass a quoted prompt to 'snow-agent agent run'.",),
        ) from err


def _cmd_agent_run(parsed: ParsedInvocation) -> int:
    from ..core.services.agent_worktrees import validate_worktree_options
    from .agent_goal import run_goal_command, validate_run_mode

    validate_run_mode(parsed)
    raw_timeout = parsed.options.get("--timeout")
    timeout = None
    if raw_timeout is not None:
        if parsed.options.get("--goal"):
            raise SnowError("invalid_arguments", "--timeout cannot be used with --goal.")
        timeout = parse_duration(raw_timeout)
        if not math.isfinite(timeout):
            raise SnowError("invalid_duration", "The duration must be finite.")
    if parsed.options.get("--goal") and parsed.options.get("--steer-socket"):
        raise SnowError("invalid_arguments", "--steer-socket cannot be used with --goal.")
    validate_worktree_options(
        worktree=parsed.options.get("--worktree"),
        worktree_base=parsed.options.get("--worktree-base"),
        session_id=parsed.options.get("--session"),
    )
    task = _run_prompt(parsed)
    if task is None:
        if parsed.options.get("--goal") or not (
            parsed.options.get("--session") or parsed.options.get("--continue")
        ):
            raise SnowError(
                "invalid_arguments", "A prompt is required.",
                next_steps=("Pass a quoted prompt or pipe text to 'snow-agent agent run'.",),
            )
    elif parsed.options.get("--goal"):
        return run_goal_command(parsed, task)

    def report_recovery(message: str) -> None:
        print(message, file=sys.stderr, flush=True)

    from ..core.agent_notify import notify_run_finished

    workspace = parsed.options.get("--cwd")
    try:
        show_wait = sys.stderr.isatty() and (
            not parsed.options.get("--json") or not stdout_is_tty()
        )
    except (OSError, ValueError, AttributeError):
        show_wait = False
    try:
        result = services.agent_run_task(
            task=task,
            reasoning=parsed.options.get("--reasoning"),
            config_path=parsed.options.get("--config"),
            model_id=parsed.options.get("--model"),
            cwd=workspace,
            session_id=parsed.options.get("--session"),
            continue_latest=bool(parsed.options.get("--continue")),
            worktree=parsed.options.get("--worktree"),
            worktree_base=parsed.options.get("--worktree-base"),
            report_recovery=report_recovery,
            report_background_wait=report_recovery if show_wait else None,
            steer_socket=parsed.options.get("--steer-socket"),
            timeout=timeout,
        )
    except SnowError as err:
        notify_run_finished(err)
        raise
    notify_run_finished(None, reply=result["reply"])
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    print(result["reply"])
    if result["files"]:
        print("files:")
        for change in result["files"]:
            print(f"  {change['path']} ({change['change']})")
    if result.get("files_incomplete"):
        print("File list may be incomplete. Some shell writes could not be verified.")
    elif not result["files"]:
        print("no files changed")
    from ..core.agent_usage import format_run_usage_line

    usage_line = format_run_usage_line(result.get("usage") or {})
    if usage_line:
        print(usage_line)
    print(f"session: {result['session_id']}")
    if result.get("worktree"):
        from .agent_worktrees import render_worktree_footer

        render_worktree_footer(result["worktree"])
    return 0

HANDLERS: dict[tuple[str, ...], Callable[[ParsedInvocation], int]] = {
    ("agent", "providers"): _cmd_agent_providers,
    ("agent", "setup"): _cmd_agent_setup,
    ("agent", "models"): _cmd_agent_models,
    ("agent", "chat"): _cmd_agent_chat,
    ("agent", "run"): _cmd_agent_run,
}
