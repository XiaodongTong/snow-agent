"""``/{skill-name}`` commands: slash menu rows and the direct invocation.

Pure functions with no Textual dependency, like ``/goal`` and ``/bg``: the
chat app asks :func:`skill_candidates` for the menu rows and hands a draft
that names no system command to :func:`run_skill_command`. Snow resolves the
skill and loads its body for that task; the model has no skill tool.
"""

from __future__ import annotations

from typing import Any

from ...core.errors import SnowError
from .commands import CHAT_COMMANDS


def skill_candidates(lister: Any) -> list[dict[str, str]]:
    """The slash menu entries: system commands, then one per effective skill.

    ``lister`` is the host's fresh-skill-discovery callable; without one (no
    skill support in this session) only the system commands are offered.
    A skill is listed as ``/{skill-name}`` with its source, so the effective
    layer of a same-named skill is visible. A skill called like a system
    command is not offered as a command: the system command keeps its name
    and the skill stays loadable on demand.
    """
    candidates: list[dict[str, str]] = list(CHAT_COMMANDS)
    if not callable(lister):
        return candidates
    taken = {cmd["name"] for cmd in CHAT_COMMANDS}
    for entry in lister().entries:
        if f"/{entry.name}" in taken:
            continue
        candidates.append(
            {
                "name": f"/{entry.name}",
                "usage": f"/{entry.name}",
                "completion": f"/{entry.name} ",
                "description": f"skill · {entry.source} · {entry.description}",
            }
        )
    return candidates


def run_skill_command(app: Any, text: str) -> bool:
    """Run ``/{skill-name} [ARGS]``; ``False`` when it names no skill.

    Snow resolves the skill and loads its body for this task. The inbox
    keeps the command as typed (transcript, pending preview, recall); the
    model receives the command plus the body. Queue delivery keeps an
    unrelated running turn intact: the idle boundary starts it.
    """
    resolver = getattr(app._tools, "resolve_skill", None)
    if not callable(resolver):
        return False
    try:
        invocation = resolver(text)
    except SnowError as err:
        app._input.set_draft("")
        app._writer.post_line(
            app._session_commands.command_error_text(err, text.split(" ", 1)[0]), "error"
        )
        return True
    if invocation is None:
        return False
    app._input.set_draft("")
    app._chat.submit(text, delivery="queue", task_text=invocation.text)
    return True
