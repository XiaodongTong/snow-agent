"""Slash command declarations and keyboard help."""

from __future__ import annotations

#: Chat slash commands. This table is the single source for the command
#: menu candidates, ``/help`` and command dispatch.
CHAT_COMMANDS: tuple[dict[str, str], ...] = (
    {
        "name": "/help",
        "action": "_command_help",
        "usage": "/help",
        "description": "show commands and key help",
    },
    {
        "name": "/model",
        "action": "_command_model",
        "usage": "/model [ID]",
        "completion": "/model ",
        "description": "pick a model and thinking intensity",
    },
    {
        "name": "/connect",
        "action": "_command_connect",
        "usage": "/connect",
        "description": "add a provider and refresh models",
    },
    {
        "name": "/skills",
        "action": "_command_skills",
        "usage": "/skills [NAME]",
        "completion": "/skills ",
        "description": "list skills, or trigger one by name",
    },
    {
        "name": "/view",
        "action": "_command_view",
        "usage": "/view",
        "description": "toggle final-only view (ctrl+t)",
    },
    {
        "name": "/clear",
        "action": "_command_clear",
        "usage": "/clear",
        "description": "reset conversation and model context",
    },
    {
        "name": "/exit",
        "action": "_command_exit",
        "usage": "/exit",
        "description": "quit snow-agent",
    },
    {
        "name": "/quit",
        "action": "_command_exit",
        "usage": "/quit",
        "description": "quit snow-agent",
    },
)


def _command_help_lines() -> list[str]:
    """Slash commands formatted for the help view."""
    lines = ["commands:"]
    for cmd in CHAT_COMMANDS:
        lines.append(f"  {cmd['usage']:<15} {cmd['description']}")
    return lines


def _key_help_lines() -> list[str]:
    """The shared key contract text for the help screen."""
    return [
        "keys:",
        "  enter           send draft (or confirm menu)",
        "  shift+enter     newline (also alt+enter, \\ + enter)",
        "  ctrl+c          stop turn or clear draft; x2 quits",
        "  esc             close menu/modal, or refocus input",
        "  shift+tab       focus tool/turn rows to expand",
        "  ctrl+d          delete right; quit when idle & empty",
        "  ctrl+r          search session input history",
        "  ctrl+o          fold or unfold finished turns",
        "  ctrl+t          toggle final-only view (also /view)",
        "  up / down       recall queue or drafts (cursor first)",
        "  pgup/dn, ^end   scroll transcript / jump to latest",
        "  ^w / ^u / ^k    delete word / line start / line end",
        "  ctrl+y / ctrl+_ yank last deletion / undo",
        "  ?               open or close this help",
        "text:",
        "  leading '/' on one line runs a command; prefix '\\'",
        "  to send as text. pasted text is never auto-run.",
    ]
