"""Install the thin ``snow`` Skill into supported agent skill directories.

The Skill is a discovery aid only: it tells calling agents that snow-agent can
delegate work, lists the delivered ``--agent`` values, and points them at
layered ``--help``. It is optional; the CLI remains fully usable without it.

The fixed Skill body lives in ``snow_agent/skills/snow/SKILL.md`` so humans can
review it. Dynamic fragments (delivered agents) use ``{{PLACEHOLDER}}``
markers substituted at install time.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .agent_adapters import adapter_registry, validate_agent_name
from .delegation_targets import GROK_BUILD_NAMES
from .errors import SnowError

SKILL_NAME = "snow"

# Canonical user-global skill roots per delivered delegation agent.
# Paths are relative to the user's home directory so tests can redirect HOME.
# Grok Build scans ~/.agents/skills alongside its own user-level skill root.
_AGENT_SKILL_RELATIVE: dict[str, tuple[str, ...]] = {
    "claude-code": (".claude", "skills"),
    "codex": (".agents", "skills"),
    "opencode": (".config", "opencode", "skills"),
    "antigravity": (".gemini", "config", "skills"),
    "zcode": (".zcode", "skills"),
    **dict.fromkeys(GROK_BUILD_NAMES, (".agents", "skills")),
}

# Prose labels for the Skill description; ids remain the CLI ``--agent`` values.
_AGENT_PROSE_NAMES: dict[str, str] = {
    "snow": "Snow",
    "codex": "Codex",
    "opencode": "OpenCode",
    "claude-code": "Claude Code",
    "antigravity": "Antigravity",
    "zcode": "ZCode",
    **dict.fromkeys(GROK_BUILD_NAMES, "Grok Build"),
}

_TEMPLATE_PATH = Path(__file__).resolve().parent.parent / "skills" / "snow" / "SKILL.md"

_PLACEHOLDER_PROSE = "{{DELEGATION_AGENT_PROSE}}"
_PLACEHOLDER_BULLETS = "{{DELEGATION_AGENT_BULLETS}}"


def skill_install_agents() -> tuple[str, ...]:
    """Agent names that accept a snow Skill install, in registry order."""
    return tuple(
        agent for agent in adapter_registry() if agent in _AGENT_SKILL_RELATIVE
    )


def skill_template_path() -> Path:
    """Path of the reviewed Skill template shipped with the package."""
    return _TEMPLATE_PATH


def render_snow_skill_markdown(agents: list[str] | None = None) -> str:
    """Load the Skill template and substitute dynamic agent fragments.

    ``agents`` defaults to the delivered delegation registry: the Skill body
    advertises every target ``delegate submit`` accepts, independent of which
    agents accept a Skill install.
    """
    selected = list(agents) if agents is not None else list(adapter_registry())
    if not selected:
        selected = list(adapter_registry())
    template = _TEMPLATE_PATH.read_text(encoding="utf-8")
    if _PLACEHOLDER_PROSE not in template or _PLACEHOLDER_BULLETS not in template:
        raise RuntimeError(
            f"Skill template {_TEMPLATE_PATH} is missing required placeholders "
            f"{_PLACEHOLDER_PROSE} and/or {_PLACEHOLDER_BULLETS}."
        )
    return (
        template.replace(_PLACEHOLDER_PROSE, _agent_prose(selected))
        .replace(_PLACEHOLDER_BULLETS, _agent_bullets(selected))
        .rstrip()
        + "\n"
    )


def skill_dir_for(agent: str, *, home: Path | None = None) -> Path:
    """Return the user-global skills directory for one agent."""
    validate_agent_name(agent)
    if agent == "snow":
        return _TEMPLATE_PATH.parent.parent
    if agent not in _AGENT_SKILL_RELATIVE:
        raise SnowError(
            "skill_target_unsupported",
            f"Agent {agent!r} has no verified Skill install location.",
            next_steps=(
                "Run 'snow-agent skill' without arguments to install into every"
                " agent with a verified Skill location.",
            ),
        )
    root = home if home is not None else Path.home()
    return root.joinpath(*_AGENT_SKILL_RELATIVE[agent])


def skill_path_for(agent: str, *, home: Path | None = None) -> Path:
    """Return the path of the snow ``SKILL.md`` for one agent."""
    return skill_dir_for(agent, home=home) / SKILL_NAME / "SKILL.md"


def install_snow_skill(
    agents: list[str] | None = None,
    *,
    home: Path | None = None,
) -> dict[str, Any]:
    """Write the thin snow Skill into each selected agent's skill directory.

    ``agents`` ``None`` or empty installs to every external target. Agents
    that share a path (Codex and the Grok Build aliases) are each reported, but that file is
    created and written once. ``created`` / ``updated`` is decided from whether
    the file existed before this call and applied to every result for that
    path. ``shared_with`` lists the other supported agents on the same path.
    Existing ``SKILL.md`` files are overwritten.
    """
    selected = _resolve_agents(agents)
    # Pre-validate every destination so a mixed list fails before any write.
    for agent in selected:
        skill_dir_for(agent, home=home)
    body = render_snow_skill_markdown()
    status_by_path: dict[Path, str] = {}
    for agent in selected:
        path = skill_path_for(agent, home=home)
        if agent == "snow":
            status_by_path[path] = "builtin"
            continue
        if path in status_by_path:
            continue
        status_by_path[path] = "updated" if path.is_file() else "created"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    installations: list[dict[str, Any]] = []
    for agent in selected:
        path = skill_path_for(agent, home=home)
        installations.append(
            {
                "agent": agent,
                "path": str(path),
                "status": status_by_path[path],
                "shared_with": _shared_with(agent),
            }
        )
    return {"installations": installations}


def _shared_with(agent: str) -> list[str]:
    """Other supported agents that install to the same skill file."""
    if agent == "snow":
        return []
    relative = _AGENT_SKILL_RELATIVE[agent]
    return [
        other
        for other in skill_install_agents()
        if other != agent and _AGENT_SKILL_RELATIVE[other] == relative
    ]


def _resolve_agents(agents: list[str] | None) -> list[str]:
    if not agents:
        return list(skill_install_agents())
    seen: set[str] = set()
    ordered: list[str] = []
    for agent in agents:
        validate_agent_name(agent)
        if agent in seen:
            continue
        seen.add(agent)
        ordered.append(agent)
    return ordered


def _agent_bullets(agents: list[str]) -> str:
    return "\n".join(f"- `{agent}`" for agent in agents)


def _agent_prose(agents: list[str]) -> str:
    names = list(dict.fromkeys(_AGENT_PROSE_NAMES.get(agent, agent) for agent in agents))
    if not names:
        return "another coding agent"
    if len(names) == 1:
        return names[0]
    if len(names) == 2:
        return f"{names[0]} or {names[1]}"
    return ", ".join(names[:-1]) + f", or {names[-1]}"


__all__ = [
    "SKILL_NAME",
    "install_snow_skill",
    "render_snow_skill_markdown",
    "skill_dir_for",
    "skill_install_agents",
    "skill_path_for",
    "skill_template_path",
]
