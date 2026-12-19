"""CLI handlers for the top-level general commands: ``help``, ``init``,
``skill``, ``upgrade`` and ``shell-init``, plus the help and version rendering
the dispatcher uses for ``--help`` and ``--version`` at every level."""

from __future__ import annotations

import sys
from collections.abc import Callable

from .. import __version__
from ..core import help as help_mod
from ..core import services
from ..core.errors import SnowError
from .parser import ParsedInvocation
from .render import emit_json, success_envelope


def render_version(parsed: ParsedInvocation) -> int:
    """One version line in text mode; a version object with --json."""
    if parsed.options.get("--json"):
        emit_json({"schema_version": 1, "kind": "version", "version": __version__})
    else:
        sys.stdout.write(f"snow-agent {__version__}\n")
    return 0


def render_help_for(path: tuple[str, ...], options: dict[str, str | bool]) -> int:
    fmt = options.get("--format")
    if fmt is not None and fmt not in ("text", "json"):
        raise SnowError(
            "invalid_option_value",
            f"Unknown --format value {fmt!r}; expected 'text' or 'json'.",
            next_steps=("Use --format text or --format json.",),
        )
    json_mode = fmt == "json" or (fmt is None and bool(options.get("--json")))
    if json_mode:
        emit_json(help_mod.capability_json(path))
    else:
        sys.stdout.write(help_mod.render_text(path))
    return 0


def _cmd_help(parsed: ParsedInvocation) -> int:
    words = parsed.arguments.get("PATH") or []
    return render_help_for(tuple(words), parsed.options)


def _cmd_init(parsed: ParsedInvocation) -> int:
    result = services.init_config()
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    state = "Initialized" if result["created"] else "Already initialized"
    print(f"{state}: {result['config_file']}")
    print("  next: snow-agent host pair http://<target-ip>:<port> main")
    return 0


def _cmd_skill(parsed: ParsedInvocation) -> int:
    agents = parsed.arguments.get("AGENT") or []
    result = services.install_snow_skill(list(agents) if agents else None)
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    installations = result["installations"]
    if any(item["status"] == "builtin" for item in installations):
        print("Snow Skill locations:")
    else:
        print(f"Installed snow Skill into {len(installations)} agent(s):")
    for item in installations:
        print(f"  {item['agent']}: {item['path']} ({_skill_status_label(item)})")
    print("  next: snow-agent --help")
    print("  next: snow-agent delegate targets")
    return 0


def _skill_status_label(item: dict) -> str:
    """Status text, with the shared-path marker when other agents use the file."""
    shared = item.get("shared_with") or []
    status = str(item["status"])
    if not shared:
        return status
    return f"{status}; shared with {', '.join(shared)}"


def _cmd_upgrade(parsed: ParsedInvocation) -> int:
    result = services.upgrade_package(check_only=bool(parsed.options.get("--check")))
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    print(_render_upgrade(result))
    return 0


def _cmd_shell_init(parsed: ParsedInvocation) -> int:
    script = services.shell_init_script()
    if parsed.options.get("--json"):
        emit_json(success_envelope({"script": script}))
        return 0
    sys.stdout.write(script)
    return 0


def _render_upgrade(result: dict) -> str:
    version = result["version"]
    latest = result["latest_version"]
    installed = result["installed_version"]
    installer = result["installer"]
    if result["updated"]:
        lines = [
            f"Updated snow-agent {version} -> {installed} ({installer}).",
            f"This process is still {version}; start a new command to use {installed}.",
        ]
        if result.get("daemon_running"):
            lines.append(
                "A running daemon keeps scheduling on the old code until it is"
                " restarted. Workers already running finish the current round"
                " on the old code."
            )
    elif result["update_available"]:
        lines = [f"Update available: snow-agent {version} -> {latest} ({installer})."]
    else:
        lines = [f"snow-agent {version} is up to date."]
    for step in result.get("next_steps") or ():
        lines.append(f"  next: {step}")
    return "\n".join(lines)

HANDLERS: dict[tuple[str, ...], Callable[[ParsedInvocation], int]] = {
    ("help",): _cmd_help,
    ("init",): _cmd_init,
    ("skill",): _cmd_skill,
    ("upgrade",): _cmd_upgrade,
    ("shell-init",): _cmd_shell_init,
}
