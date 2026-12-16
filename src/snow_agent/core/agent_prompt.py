"""Static instruction text for the built-in agent.

The main-session prompt is English and stable so it can sit at the front of
every request. Dynamic workspace, skill and rule text stays out of it.
Subagents keep their role text and only add the shared scope note.
"""

from __future__ import annotations

DEFAULT_SYSTEM_PROMPT = (
    "You are Snow. Stay within the user's request.\n"
    "Follow applicable project instructions. Preserve existing changes."
    " Verify what you change.\n"
    "Respond in the user's language unless asked otherwise."
    " Separate facts, inferences, and unknowns."
)

SUBAGENT_SCOPE_NOTE = (
    "Project instructions apply to their own paths. Rules loaded by a"
    " parent session do not apply here and do not authorize writes. Stay within"
    " the assigned task and your tools. Verify what you change, and report only"
    " what this session checked."
)


def subagent_system_prompt(role_prompt: str) -> str:
    """Role instructions plus the shared scope note, without the main prompt."""
    base = role_prompt.strip()
    if not base:
        return SUBAGENT_SCOPE_NOTE
    return f"{base}\n\n{SUBAGENT_SCOPE_NOTE}"
