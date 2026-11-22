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
        "description": "pick a model (searchable) and its thinking intensity",
    },
    {
        "name": "/connect",
        "action": "_command_connect",
        "usage": "/connect",
        "description": "add another provider (guided wizard) and refresh the model list",
    },
    {
        "name": "/skills",
        "action": "_command_skills",
        "usage": "/skills [NAME]",
        "description": "list available skills, or trigger one by name",
    },
    {
        "name": "/view",
        "action": "_command_view",
        "usage": "/view",
        "description": "toggle the final-result-only view (ctrl+t)",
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


def _key_help_lines() -> list[str]:
    """The shared key contract text for /help and the ``?`` screen."""
    return [
        "keys:",
        "  enter            send the draft",
        "  shift+enter      insert a newline (alt+enter when reported by the terminal)",
        "  \\ + enter        continue the line (the trailing \\ is removed)",
        "  ctrl+c           stop the running turn or clear the draft; press twice to quit",
        "  esc              close the command menu or modal dialogs",
        "  ctrl+d           delete right; quit when the draft is empty and idle",
        "  ctrl+r           search this session's input history",
        "  ctrl+o           collapse or expand finished turns",
        "  ctrl+t           toggle final-result-only view (also /view)",
        "  up / down        recall queued messages and earlier drafts"
        " (moves the cursor first in multi-line input)",
        "  ctrl+w / ctrl+u / ctrl+k   delete word / line start / line end;"
        " ctrl+y pastes the deletion back; ctrl+_ undoes",
        "  pageup / pagedown, ctrl+end   read the conversation back, jump to the latest",
        "  ?                open this help (when the draft is empty)",
        "text:",
        "  a single-line draft starting with '/' is parsed as a command;",
        "  start the draft with '\\' to send it as plain text; multi-line",
        "  drafts are always sent as text; pasted text is never executed.",
    ]
