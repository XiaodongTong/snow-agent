"""Handlers of the ``snow-agent agent search`` commands.

The WebSearch provider configuration lives in the service layer
(:mod:`snow_agent.core.services`); this module only reads the parsed
invocation, forwards the secret from standard input and renders the result.
It is a module of its own because ``app.py`` sits close to the per-file size
budget.
"""

from __future__ import annotations

import sys
from collections.abc import Callable

from ..core import services
from ..core.errors import SnowError
from .parser import ParsedInvocation
from .render import emit_json, success_envelope


def read_secret_stdin() -> str | None:
    """Read a piped secret from stdin; ``None`` when stdin is a TTY or unavailable."""
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return None
        buf = getattr(sys.stdin, "buffer", None)
        if buf is not None:
            raw = buf.read()
            if isinstance(raw, (bytes, bytearray)):
                return bytes(raw).decode("utf-8")
        text = sys.stdin.read()
        return text if isinstance(text, str) else None
    except (OSError, ValueError, AttributeError, UnicodeDecodeError):
        return None


def _cmd_agent_search_list(parsed: ParsedInvocation) -> int:
    result = services.agent_search_list()
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    print(f"Search providers ({result['config_path']}):")
    for item in result["providers"]:
        state = "configured" if item["configured"] else "not configured"
        marker = "  [default]" if item["default"] else ""
        print(f"  {item['id']:<10}{item['name']:<10}{state}{marker}")
    for item in result["unrecognized"]:
        print(f"  {item['id']:<10}{'':<10}configured, but not supported by this build")
    if result["default_provider"] is None:
        print("  next: snow-agent agent search add --provider ID --api-key-stdin")
    return 0


def _cmd_agent_search_add(parsed: ParsedInvocation) -> int:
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
    stdin_key = read_secret_stdin() if (wants_stdin or key_file is None) else None
    result = services.agent_search_add(
        provider_id=str(parsed.options["--provider"]),
        api_key_stdin=stdin_key,
        api_key_file=str(key_file) if key_file is not None else None,
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    provider = result["provider"]
    source = "an inline key" if provider["key_source"] == "inline" else "a key file reference"
    suffix = "; it is the default" if result["default_provider"] == provider["id"] else ""
    print(
        f"Saved the {provider['name']} credential to {result['config_path']}"
        f" ({source}){suffix}."
    )
    if result["default_provider"] is None:
        print("  next: snow-agent agent search default ID")
    return 0


def _cmd_agent_search_default(parsed: ParsedInvocation) -> int:
    result = services.agent_search_set_default(str(parsed.arguments["PROVIDER"]))
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    print(
        f"Default search provider: {result['default_provider']}"
        f" ({result['config_path']})."
    )
    return 0


def _cmd_agent_search_remove(parsed: ParsedInvocation) -> int:
    result = services.agent_search_remove(str(parsed.arguments["PROVIDER"]))
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    print(f"Removed search provider '{result['removed']}' from {result['config_path']}.")
    default = result["default_provider"]
    if default is None:
        print("  No search provider is configured now.")
    else:
        print(f"  next default: {default}")
    return 0


HANDLERS: dict[tuple[str, ...], Callable[[ParsedInvocation], int]] = {
    ('agent', 'search', 'list'): _cmd_agent_search_list,
    ('agent', 'search', 'add'): _cmd_agent_search_add,
    ('agent', 'search', 'default'): _cmd_agent_search_default,
    ('agent', 'search', 'remove'): _cmd_agent_search_remove,
}
