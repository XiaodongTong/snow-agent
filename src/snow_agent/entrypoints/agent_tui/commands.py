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
        "name": "/search",
        "action": "_command_search",
        "usage": "/search [add ID]",
        "completion": "/search ",
        "description": "search providers: list / add / default / remove",
    },
    {
        "name": "/skills",
        "action": "_command_skills",
        "usage": "/skills [NAME]",
        "completion": "/skills ",
        "description": "list skills, or trigger one by name",
    },
    {
        "name": "/goal",
        "action": "_command_goal",
        "usage": "/goal [ARGS]",
        "completion": "/goal ",
        "description": "goal loop: start / status / pause / resume / clear",
    },
    {
        "name": "/sessions",
        "action": "_command_sessions",
        "usage": "/sessions [all]",
        "description": "list saved sessions (all: every workspace)",
    },
    {
        "name": "/resume",
        "action": "_command_resume",
        "usage": "/resume [ID]",
        "completion": "/resume ",
        "description": "switch to a saved session",
    },
    {
        "name": "/new",
        "action": "_command_new",
        "usage": "/new",
        "description": "start a fresh unsaved session",
    },
    {
        "name": "/view",
        "action": "_command_view",
        "usage": "/view",
        "description": "toggle final-only output (ctrl+t)",
    },
    {
        "name": "/usage",
        "action": "_command_usage",
        "usage": "/usage",
        "description": "show token usage and context window details",
    },
    {
        "name": "/steer",
        "action": "_command_steer",
        "usage": "/steer [TEXT]",
        "completion": "/steer ",
        "description": "steer now, or promote the oldest queued item",
    },
    {
        "name": "/queue",
        "action": "_command_queue",
        "usage": "/queue [TEXT]",
        "completion": "/queue ",
        "description": "queue a follow-up, or list pending items",
    },
    {
        "name": "/clear",
        "action": "_command_clear",
        "usage": "/clear",
        "description": "start a fresh session (keeps saved history)",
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
        "  enter           send: steer the running turn, or start the next",
        "  ctrl+n          queue the draft (also ctrl+enter); runs after",
        "  ctrl+p          promote the oldest queued item to steer",
        "  shift+enter     newline (also alt+enter, \\ + enter)",
        "  ctrl+c          stop turn (keeps pending steer/queue), pause a",
        "                  running goal, or clear draft; x2 quits",
        "  esc             close menu/modal, or refocus input",
        "  ctrl+d          delete right; quit when idle & empty",
        "  ctrl+r          search session input history",
        "  ctrl+o          tool detail on later tool rows",
        "  ctrl+t          final-only output (also /view)",
        "  ctrl+e          expand or collapse the one-line thinking view",
        "  up / down       recall pending or drafts (cursor first)",
        "  pgup/dn, ^end   move the draft cursor (history scrolls in the terminal)",
        "  ^w / ^u / ^k    delete word / line start / line end",
        "  ctrl+y / ctrl+_ yank last deletion / undo",
        "  ?               open or close this help",
        "text:",
        "  leading '/' on one line runs a command; prefix '\\'",
        "  to send as text. pasted text is never auto-run.",
        "scrollback:",
        "  the conversation prints above this region; the terminal's own",
        "  scrollbar, wheel and selection read it. printed lines are final.",
    ]
