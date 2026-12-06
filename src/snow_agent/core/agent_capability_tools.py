"""The built-in agent's composite toolset and the skill context of a session.

:class:`AgentTools` composes the workspace file tools
(:mod:`~snow_agent.core.agent_tools`) and the web tools
(:mod:`~snow_agent.core.agent_web_tools`) behind one ``schemas`` /
``execute`` / ``changed_files`` / ``interrupt`` surface for
:class:`~snow_agent.core.agent_loop.AgentSession`, and owns the skill side
of a session: the summary list that seeds the conversation
(:meth:`AgentTools.primer`) and the resolution of an explicit
``/{skill-name}`` draft (:meth:`AgentTools.resolve_skill`). The model has no
skill tool: it reads a skill's ``SKILL.md`` and companion files with the
ordinary file tools once a request matches.

The model-facing contract mirrors ``WorkspaceTools``: JSON Schema lists, and
``execute`` returning ``{"ok": ..., "data"|"error"}`` envelopes that never
raise. The loop executes tools on a worker thread so a slow web fetch cannot
freeze the UI. The web tools (WebFetch and WebSearch) are always present and
interrupt like Bash: stopping the turn cuts their network calls short.
"""

from __future__ import annotations

import os
from collections.abc import Collection
from pathlib import Path
from typing import Any

from .agent_skills import (
    SUBAGENT_EXCLUDED_SKILLS,
    SkillCatalog,
    SkillExclusion,
    SkillInvocation,
    discover_skills,
    session_primer,
    skill_invocation,
)
from .agent_subagent_roles import SubagentRoles, load_subagent_roles
from .agent_tools import FileChange, WorkspaceTools
from .agent_web_tools import WebTools
from .config import resolve_config_dir


def _error(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": {"code": code, "message": message}}


def _same_target(first: Path, second: Path) -> bool:
    if first == second:
        return True
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def _merge_exclusions(*groups: Collection[SkillExclusion]) -> tuple[SkillExclusion, ...]:
    merged: list[SkillExclusion] = []
    seen: set[tuple[str, str | None]] = set()
    for group in groups:
        for rule in group:
            key = (rule.name.strip().lower(), rule.source)
            if key not in seen:
                seen.add(key)
                merged.append(SkillExclusion(name=rule.name.strip(), source=rule.source))
    return tuple(merged)


class AgentTools:
    """Composite toolset: workspace file tools and web tools, plus skills.

    Owns the single ``schemas`` / ``execute`` / ``changed_files`` /
    ``interrupt`` surface the agent loop consumes, the session-start primer
    and the ``/{skill-name}`` resolution. ``root`` keeps working so callers
    can treat it like a ``WorkspaceTools``.
    """

    def __init__(
        self,
        root: Path,
        *,
        config_dir: Path | None = None,
        model_config_path: Path | None = None,
        allowed: frozenset[str] | None = None,
        excluded_skills: Collection[SkillExclusion] = (),
    ) -> None:
        self._config_dir = resolve_config_dir(config_dir)
        self.model_config_path = model_config_path
        self._allowed = allowed
        self._excluded_skills = _merge_exclusions(excluded_skills)
        self._workspace = WorkspaceTools(root, read_guard=self._check_read_allowed)
        self._web = WebTools()

    @property
    def root(self) -> Path:
        """Resolved absolute path of the workspace directory."""
        return self._workspace.root

    @property
    def workspace(self) -> WorkspaceTools:
        """The workspace file tools (Glob/Grep/Read/Write/Edit/Bash)."""
        return self._workspace

    @property
    def web(self) -> WebTools:
        """The WebFetch / WebSearch tools."""
        return self._web

    def _base_schemas(self) -> list[dict]:
        return self._workspace.schemas() + self._web.schemas()

    def allows(self, name: str) -> bool:
        return self._allowed is None or name in self._allowed

    def schemas(self) -> list[dict]:
        """Schemas of the synchronous tools allowed in this session."""
        return [schema for schema in self._base_schemas() if self.allows(schema["name"])]

    def _worker_tool_names(self) -> frozenset[str]:
        return frozenset(schema["name"] for schema in self._base_schemas())

    def load_subagent_roles(self) -> SubagentRoles:
        return load_subagent_roles(self._config_dir, self._worker_tool_names())

    def for_subagent(
        self,
        allowed: frozenset[str] | None,
        *,
        excluded_skills: Collection[SkillExclusion] = (),
    ) -> AgentTools:
        worker_names = self._worker_tool_names()
        effective = worker_names if allowed is None else (frozenset(allowed) & worker_names)
        return AgentTools(
            self.root,
            config_dir=self._config_dir,
            model_config_path=self.model_config_path,
            allowed=effective,
            excluded_skills=_merge_exclusions(
                self._excluded_skills, SUBAGENT_EXCLUDED_SKILLS, excluded_skills
            ),
        )

    def _check_read_allowed(self, target: Path) -> tuple[str, str] | None:
        if not self._excluded_skills:
            return None
        for entry in self.list_skills().excluded:
            if _same_target(target, entry.target):
                return (
                    "skill_not_allowed",
                    f"Skill {entry.name!r} ({entry.source}) is not available in this session.",
                )
        return None

    def execute(self, name: str, params: dict) -> dict:
        """Dispatch one tool call to its tool set; always returns a result envelope."""
        if isinstance(name, str) and not self.allows(name):
            self._workspace._set_last_display(None)
            return _error("unknown_tool", f"Unknown tool {name!r}.")
        if isinstance(name, str) and name in ("WebFetch", "WebSearch"):
            self._workspace._set_last_display(None)
            return self._web.execute(name, params)
        return self._workspace.execute(name, params)

    def take_last_display(self) -> dict[str, Any] | None:
        """Pop the display-only metadata recorded by the latest Write / Edit."""
        return self._workspace.take_last_display()

    def changed_files(self) -> tuple[FileChange, ...]:
        """Files changed this session, in first-change order, no duplicates."""
        return self._workspace.changed_files()

    def interrupt(self) -> None:
        """Stop what is running: the Bash process group and the web calls; idle no-op."""
        self._workspace.interrupt()
        self._web.interrupt()

    @property
    def background(self) -> Any:
        """Background Bash command manager bound to the workspace tools."""
        return self._workspace.background

    def set_turn_token(self, token: object | None) -> None:
        """Tag foreground Bash calls with the running turn token."""
        self._workspace.set_turn_token(token)

    def close(self) -> None:
        """Terminate every running background command owned by this toolset."""
        self._workspace.close()

    # ---- skills -----------------------------------------------------------------

    def list_skills(self) -> SkillCatalog:
        """Fresh discovery pass: skills change on disk while a session runs."""
        return discover_skills(self.root, self._config_dir, exclude=self._excluded_skills)

    def resolve_skill(self, text: str) -> SkillInvocation | None:
        """Resolve an explicit ``/{skill-name} [ARGS]`` draft.

        ``None`` when ``text`` is not a skill command or names no discovered
        skill. Raises :class:`~snow_agent.core.errors.SnowError`
        (``skill_unreadable``) when the named skill's body cannot be read.
        """
        return skill_invocation(self.list_skills(), text)

    def primer(self) -> str:
        """The session-start context block: workspace and skill summaries."""
        return session_primer(self.list_skills(), self.root)


__all__ = ["AgentTools"]
