"""Render text help and machine-readable capability objects.

Both outputs derive from the same declarations in
:mod:`snow_agent.core.capabilities`; reading help never touches the network,
a daemon or any configuration.
"""

from __future__ import annotations

from .. import __version__
from .capabilities import PLANNED_COMMANDS, ROOT, CommandDecl, OptDecl
from .errors import SnowError

OPTION_HELP = OptDecl(
    flag="--help", placeholder=None, help="Show this help.", kind="flag", alias="-h"
)


def _unknown(path: tuple[str, ...]) -> SnowError:
    shown = " ".join(path) if path else "<empty path>"
    return SnowError(
        "unknown_command",
        f"There is no command '{shown}'.",
        next_steps=(
            "Run 'snow-agent --help' to see available commands.",
            "Run 'snow-agent help COMMAND' for any command.",
        ),
    )


def resolve(path: tuple[str, ...]) -> CommandDecl:
    """Resolve a help path to its declaration, rejecting planned commands."""
    if path and path[0] in PLANNED_COMMANDS:
        raise SnowError(
            "not_available",
            f"Command '{path[0]}' is planned but not available in this build.",
            next_steps=("Run 'snow-agent --help' to see available commands.",),
        )
    current: CommandDecl | None = ROOT
    for name in path:
        current = current.child(name) if current else None
    if current is None:
        raise _unknown(path)
    return current


def _pad(text: str, width: int) -> str:
    return text if len(text) >= width else text + " " * (width - len(text))


def _opt_label(opt: OptDecl) -> str:
    label = f"{opt.flag} {opt.placeholder}" if opt.placeholder else opt.flag
    return f"{label}, {opt.alias}" if opt.alias else label


def render_text(path: tuple[str, ...]) -> str:
    """Render the layered text help for a command path (root when empty)."""
    decl = resolve(path)
    lines: list[str] = []
    title = " ".join(("snow-agent", *path)) if path else "snow-agent"
    lines.append(f"{title} — {decl.summary}")
    if decl.details:
        lines.append("")
        lines.append(decl.details)

    lines.append("")
    lines.append("USAGE")
    lines.append(f"  {decl.usage}")

    if decl.arguments:
        lines.append("")
        lines.append("ARGUMENTS")
        width = max(len(arg.name) + (3 if arg.variadic else 0) for arg in decl.arguments) + 2
        for arg in decl.arguments:
            label = arg.name + ("..." if arg.variadic else "")
            required = "" if arg.required else " (optional)"
            lines.append(f"  {_pad(label, width)}{arg.help}{required}")

    options = list(decl.options)
    if path != ():
        options.append(OPTION_HELP)
    if options:
        lines.append("")
        lines.append("OPTIONS")
        width = max(len(_opt_label(opt)) for opt in options) + 2
        for opt in options:
            suffix = ""
            if opt.kind == "value" and opt.default is not None:
                suffix = f" (default: {opt.default})"
            if opt.repeatable:
                suffix += " (repeatable)"
            lines.append(f"  {_pad(_opt_label(opt), width)}{opt.help}{suffix}")

    if decl.subcommands:
        lines.append("")
        lines.append("SUBCOMMANDS")
        width = max(len(sub.name) for sub in decl.subcommands) + 2
        for sub in decl.subcommands:
            lines.append(f"  {_pad(sub.name, width)}{sub.summary}")

    if decl.examples:
        lines.append("")
        lines.append("EXAMPLES")
        for example in decl.examples:
            lines.append(f"  {example}")

    if decl.output:
        lines.append("")
        lines.append("OUTPUT")
        lines.append(f"  {decl.output}")

    if decl.errors:
        lines.append("")
        lines.append("ERRORS")
        width = max(len(code) for code, _ in decl.errors) + 2
        for code, description in decl.errors:
            lines.append(f"  {_pad(code, width)}{description}")

    if decl.next_steps:
        lines.append("")
        lines.append("NEXT STEPS")
        for step in decl.next_steps:
            lines.append(f"  {step}")

    if decl.side_effects:
        lines.append("")
        lines.append("SIDE EFFECTS")
        lines.append(f"  {decl.side_effects}")

    if decl.extra:
        lines.append("")
        lines.extend(decl.extra)

    return "\n".join(lines).rstrip() + "\n"


def capability_json(path: tuple[str, ...]) -> dict:
    """Return the machine-readable capability object for a command path."""
    decl = resolve(path)
    options = list(decl.options)
    if path != ():
        # Mirror render_text: every non-root command accepts --help.
        options.append(OPTION_HELP)
    return {
        "schema_version": 1,
        "kind": "capability",
        "version": __version__,
        "path": list(path),
        "status": "available",
        "summary": decl.summary,
        "details": decl.details,
        "usage": decl.usage,
        "arguments": [
            {
                "name": arg.name,
                "required": arg.required,
                "variadic": arg.variadic,
                "help": arg.help,
            }
            for arg in decl.arguments
        ],
        "options": [
            {
                "flag": opt.flag,
                "alias": opt.alias,
                "placeholder": opt.placeholder,
                "kind": opt.kind,
                "required": opt.required,
                "default": opt.default,
                "repeatable": opt.repeatable,
                "help": opt.help,
            }
            for opt in options
        ],
        "examples": list(decl.examples),
        "output": decl.output,
        "errors": [{"code": code, "description": description} for code, description in decl.errors],
        "next_steps": list(decl.next_steps),
        "side_effects": decl.side_effects,
        "subcommands": [
            {"name": sub.name, "summary": sub.summary, "status": "available"}
            for sub in decl.subcommands
        ],
        "planned_commands": list(PLANNED_COMMANDS) if path == () else [],
    }
