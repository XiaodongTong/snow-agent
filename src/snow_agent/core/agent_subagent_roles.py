"""Discover and validate the role configuration for an in-process session tree."""

from __future__ import annotations

import contextlib
import tempfile
from collections.abc import Collection
from dataclasses import dataclass, replace
from importlib.resources import files
from pathlib import Path
from typing import Literal

import yaml

from . import platform_fs as fs
from .agent_plan import EXPLORER_ROLE, READ_ONLY_TOOLS
from .errors import SnowError

BUILTIN_SUBAGENT_ROLES: tuple[str, ...] = ("browser", "explore", "general")

#: Tool names not grantable to a subagent role. A role file may still list
#: them; they are dropped from the role's tools instead of invalidating it.
_RETIRED_TOOLS = frozenset({"Subagent", "Skill", "SkillCreate", "Snow"})
_EXPLORE_TOOLS = frozenset({"Glob", "Grep", "Read", "WebFetch", "WebSearch", "Bash"})


@dataclass(frozen=True)
class SubagentRole:
    id: str
    path: Path
    description: str
    model: str
    thinking: str
    tools: frozenset[str]
    system_prompt: str
    tag: str = ""
    isolation: Literal["none", "worktree"] = "none"


@dataclass(frozen=True)
class SubagentRoles:
    directory: Path
    roles: dict[str, SubagentRole]
    errors: dict[str, SnowError]

    def get(self, role_id: str) -> SubagentRole:
        if role_id in self.errors:
            raise self.errors[role_id]
        if role_id in self.roles:
            return self.roles[role_id]
        available = ", ".join(self.roles) or "(none)"
        raise SnowError(
            "subagent_role_not_found",
            f"No role {role_id!r} in {self.directory}. Available roles: {available}.",
        )

    def schema(self) -> dict:
        roles = "\n".join(
            f"- {role.id}: {role.description}"
            + (" [isolated worktree]" if role.isolation == "worktree" else "")
            for role in self.roles.values()
        )
        return {
            "type": "function",
            "name": "Subagent",
            "description": (
                "Run a separate agent in this workspace. It only sees its own instructions "
                "and the task you provide. Set background=true to continue without waiting; "
                "you will receive a completion notification with the same run ID.\n"
                f"Available roles:\n{roles or '(none)'}"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "role": {"type": "string", "minLength": 1, "description": "Role ID."},
                    "task": {
                        "type": "string",
                        "minLength": 1,
                        "description": "Self-contained task and the context needed to complete it.",
                    },
                    "title": {
                        "type": "string",
                        "minLength": 1,
                        "description": "Short label summarizing this subtask.",
                    },
                    "background": {"type": "boolean", "default": False},
                },
                "required": ["role", "task"],
                "additionalProperties": False,
            },
        }


def load_subagent_roles(config_dir: Path, tool_names: Collection[str]) -> SubagentRoles:
    directory = config_dir / "subagent"
    roles: dict[str, SubagentRole] = {}
    errors: dict[str, SnowError] = {}
    for role_id in BUILTIN_SUBAGENT_ROLES:
        path = directory / role_id / "config.yaml"
        try:
            _seed_role(path, role_id)
        except OSError:
            errors[role_id] = _invalid(path, "Could not install the default role file.")
    try:
        directories = sorted(path for path in directory.iterdir() if path.is_dir())
    except OSError:
        directories = []
    for role_dir in directories:
        path = role_dir / "config.yaml"
        try:
            roles[role_dir.name] = _load_role(path, tool_names)
        except SnowError as err:
            errors[role_dir.name] = err
    return SubagentRoles(directory, roles, errors)


def plan_roles(roles: SubagentRoles) -> SubagentRoles:
    """The Plan-mode view of ``roles``: read-only exploration only.

    ``explore`` stays without its shell, a custom role stays when every tool
    it holds is read-only, and each other role (``general``, ``browser``, and
    any role requesting ``isolation: worktree``) gives way to the error the
    model reads when it asks for that role.
    """
    visible: dict[str, SubagentRole] = {}
    errors = dict(roles.errors)
    for role_id, role in roles.roles.items():
        if role.isolation == "worktree":
            errors[role_id] = SnowError(
                "subagent_role_not_allowed",
                f"Role {role_id!r} requires an isolated git worktree, which Plan mode"
                " does not allow. Only read-only roles are available; ask the user to"
                " switch to Auto mode if the task needs this role.",
            )
            continue
        if role_id == EXPLORER_ROLE:
            tools = role.tools & READ_ONLY_TOOLS
            if tools:
                visible[role_id] = replace(role, tools=tools)
                continue
        elif role.tools <= READ_ONLY_TOOLS:
            visible[role_id] = role
            continue
        errors[role_id] = SnowError(
            "subagent_role_not_allowed",
            f"Role {role_id!r} can write files or run commands, which Plan mode"
            " does not allow. Only read-only roles are available; ask the user to"
            " switch to Auto mode if the task needs this role.",
        )
    return SubagentRoles(roles.directory, visible, errors)


def _seed_role(path: Path, role_id: str) -> None:
    if path.exists() or path.is_symlink():
        return
    template = files("snow_agent.core").joinpath("subagent_roles", f"{role_id}.yaml")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Publish the complete template without replacing a file written by another session.
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            file.write(template.read_bytes())
        with contextlib.suppress(FileExistsError):
            fs.atomic_link_or_replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _invalid(path: Path, message: str) -> SnowError:
    return SnowError("subagent_role_invalid", f"{path}: {message}")


def _load_role(path: Path, tool_names: Collection[str]) -> SubagentRole:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError, RecursionError) as err:
        raise _invalid(path, "Expected a readable UTF-8 YAML role configuration.") from err
    if not isinstance(raw, dict):
        raise _invalid(path, "Expected a YAML mapping.")
    strings: dict[str, str] = {}
    for field in ("description", "model", "thinking", "system_prompt"):
        value = raw.get(field)
        if not isinstance(value, str) or not value.strip():
            raise _invalid(path, f"'{field}' must be a non-empty string.")
        strings[field] = value.strip()
    model = strings["model"]
    provider, _, model_name = model.partition("/")
    if model != "default" and (not provider or not model_name):
        raise _invalid(path, "'model' must be 'default' or 'provider/model'.")
    role_id = path.parent.name
    available = frozenset(tool_names) - _RETIRED_TOOLS
    role_scope = (available & _EXPLORE_TOOLS) if role_id == "explore" else available
    tools = raw.get("tools")
    if tools == "*":
        allowed = role_scope
    else:
        if not isinstance(tools, list) or any(not isinstance(name, str) for name in tools):
            raise _invalid(path, "'tools' must be '*' or a list of known tool names.")
        # Retired or non-delegable names stay accepted so earlier role files
        # keep loading; unknown tool typos still fail validation.
        names = [name for name in tools if name not in _RETIRED_TOOLS]
        unknown = sorted(set(names) - available)
        if unknown:
            raise _invalid(
                path, f"'tools' lists unknown tool names: {', '.join(unknown)}."
            )
        allowed = frozenset(name for name in names if name in role_scope)
    tag = raw.get("tag", "")
    if "tag" in raw and (not isinstance(tag, str) or not tag.strip()):
        raise _invalid(path, "'tag' must be a non-empty string.")
    strings["tag"] = tag.strip()
    raw_isolation = raw.get("isolation", "none")
    if not isinstance(raw_isolation, str) or raw_isolation not in ("none", "worktree"):
        raise _invalid(path, "'isolation' must be 'none' or 'worktree'.")
    isolation: Literal["none", "worktree"] = (
        "worktree" if raw_isolation == "worktree" else "none"
    )
    return SubagentRole(id=role_id, path=path, tools=allowed, isolation=isolation, **strings)
