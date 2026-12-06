"""Capability tools for the built-in agent: Skill, SkillCreate and Snow.

Extends the workspace file tools (:mod:`~snow_agent.core.agent_tools`) with
the skills lifecycle and direct execution of Snow's delegation and task
capabilities. The model-facing contract mirrors ``WorkspaceTools``: JSON
Schema lists, and ``execute`` returning ``{"ok": ..., "data"|"error"}``
envelopes that never raise. Errors carry machine-readable codes plus
``next_steps`` so the model can self-correct inside the same turn.

- ``Skill`` lists the effective skill catalog (name/source/description plus
  skipped diagnostics) without arguments, loads one skill's full ``SKILL.md``
  by name, and reads companion files through its ``file`` parameter.
- ``SkillCreate`` writes a new skill into the project
  (``<workspace>/.agents/skills/``) or global (``<config-dir>/skills/``)
  layer, creating missing directories; existing skills are never
  overwritten. Created project files join the workspace change ledger as
  ``created`` - the one ledger of the session, so a later Edit keeps them
  reported as ``created``.
- ``Snow`` executes snow-agent capabilities through the injected
  :class:`SnowOps` backend (``services.ServiceSnowOps`` in production) -
  delegation targets and models, daemon status, plan submission and task
  list/show/cancel/pause/resume/delete - so results are real data, never
  instructions to run commands by hand.

``AgentTools`` composes the workspace, capability and web tools behind one
``schemas`` / ``execute`` / ``changed_files`` / ``interrupt`` surface for
:class:`~snow_agent.core.agent_loop.AgentSession`. Snow calls run through the
service layer without spawning processes; the loop executes tools on a worker
thread so a slow daemon cannot freeze the UI. The web tools (WebFetch and
WebSearch, :mod:`~snow_agent.core.agent_web_tools`) are always present and
interrupt like Bash: stopping the turn cuts their network calls short.

Companion files stay inside their skill directory (relative paths only);
symlinks are followed when reading them.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Protocol

from .agent_skills import (
    SkillCatalog,
    companion_files,
    create_skill,
    discover_skills,
    read_skill_file,
    session_primer,
    skill_body,
)
from .agent_subagent_roles import SubagentRoles, load_subagent_roles
from .agent_tools import FileChange, WorkspaceTools
from .agent_web_tools import WebTools
from .config import resolve_config_dir
from .errors import SnowError
from .logutil import log_event

#: Maximum encoded bytes accepted for one SkillCreate SKILL.md or companion file.
MAX_SKILL_WRITE_BYTES = 256 * 1024
#: Snow submit plan text cap; larger plans must go through a workspace file.
MAX_SNOW_TASK_CHARS = 512 * 1024

_PARAM_SPECS: dict[str, dict[str, dict[str, Any]]] = {
    "Skill": {
        "name": {
            "type": "string",
            "minLength": 1,
            "maxLength": 64,
            "description": (
                "Skill name to load (see the session's skill list). Omit to"
                " list the effective skills and any skipped directories."
            ),
        },
        "file": {
            "type": "string",
            "minLength": 1,
            "maxLength": 4096,
            "description": (
                "Companion file path relative to the skill directory, e.g."
                " 'references/spec.md'; requires 'name'."
            ),
        },
    },
    "SkillCreate": {
        "name": {
            "type": "string",
            "minLength": 1,
            "maxLength": 64,
            "description": (
                "Skill name: lowercase slug of letters, digits, '.', '_' or"
                " '-'; the directory name and the frontmatter 'name'."
            ),
        },
        "target": {
            "type": "string",
            "minLength": 1,
            "maxLength": 16,
            "description": (
                "'project' writes <workspace>/.agents/skills/<name>/,"
                " 'global' writes <config-dir>/skills/<name>/."
            ),
        },
        "content": {
            "type": "string",
            "minLength": 1,
            "maxLength": MAX_SKILL_WRITE_BYTES,
            "description": (
                "Full SKILL.md text: '---' frontmatter with matching 'name'"
                " and a triggering 'description', then Markdown instructions."
            ),
        },
        "files": {
            "type": "array",
            "description": (
                "Optional companion files as {path, content} objects; paths"
                " stay inside the skill directory."
            ),
        },
    },
    "Snow": {
        "operation": {
            "type": "string",
            "minLength": 1,
            "maxLength": 24,
            "description": (
                "One of: targets, models, daemon_status, submit, task_list,"
                " task_show, task_cancel, task_pause, task_resume, task_delete."
            ),
        },
        "agent": {
            "type": "string",
            "minLength": 1,
            "maxLength": 32,
            "description": (
                "Delegation target id ('models', 'submit'): codex, opencode, claude-code,"
                " antigravity, zcode, or Grok Build (cursor, grok, grok-build)."
            ),
        },
        "task": {
            "type": "string",
            "minLength": 1,
            "maxLength": MAX_SNOW_TASK_CHARS,
            "description": "Plan text for 'submit'; exactly one of task/file.",
        },
        "file": {
            "type": "string",
            "minLength": 1,
            "maxLength": 4096,
            "description": "Workspace-relative plan file for 'submit'; xor task.",
        },
        "title": {
            "type": "string",
            "minLength": 1,
            "maxLength": 200,
            "description": "One-line task title for 'submit' (<50 chars).",
        },
        "workflow": {
            "type": "string",
            "minLength": 1,
            "maxLength": 24,
            "description": "'coding' (default) or 'free' for 'submit'.",
        },
        "host": {
            "type": "string",
            "minLength": 1,
            "maxLength": 64,
            "description": "Execution device name; defaults to 'local'.",
        },
        "provider": {
            "type": "string",
            "minLength": 1,
            "maxLength": 64,
            "description": "Optional provider pin for 'submit'.",
        },
        "model": {
            "type": "string",
            "minLength": 1,
            "maxLength": 128,
            "description": "Optional model id pin for 'submit'.",
        },
        "reasoning": {
            "type": "string",
            "minLength": 1,
            "maxLength": 32,
            "description": "Optional thinking intensity pin for 'submit'.",
        },
        "fast": {
            "type": "boolean",
            "description": "Pin the fast model tier for 'submit'.",
        },
        "task_id": {
            "type": "string",
            "minLength": 1,
            "maxLength": 64,
            "description": "Task id for task_* operations.",
        },
        "view": {
            "type": "string",
            "minLength": 1,
            "maxLength": 16,
            "description": "'queue' (default) or 'history' for 'task_list'.",
        },
        "limit": {
            "type": "integer",
            "minimum": 1,
            "maximum": 20,
            "description": "Page size for 'task_list' (1-20).",
        },
        "cursor": {
            "type": "string",
            "minLength": 1,
            "maxLength": 256,
            "description": "Pagination cursor for 'task_list'.",
        },
    },
}

_TOOL_DESCRIPTIONS: dict[str, str] = {
    "Skill": (
        "List the available skills (no arguments) or load one skill's full"
        " SKILL.md instructions by name. Loading is on demand: read a skill"
        " before acting on a request that matches its description. With"
        " 'file', return one companion file of that skill."
    ),
    "SkillCreate": (
        "Create a NEW skill directory with SKILL.md and optional companion"
        " files in the project (.agents/skills) or global (config-dir skills)"
        " layer. Existing skills are never overwritten; the created skill is"
        " immediately discoverable."
    ),
    "Snow": (
        "Execute snow-agent capabilities directly: list delegation targets"
        " ('targets'), provider/model catalogs ('models'), daemon status,"
        " submit a delegation plan ('submit' with plan text or a"
        " workspace-relative plan file), and list/show/cancel/pause/resume/"
        "delete delegated tasks. Returns the real result data."
    ),
}

_TOOL_REQUIRED: dict[str, list[str]] = {
    "SkillCreate": ["name", "target", "content"],
    "Snow": ["operation"],
}

# Required and allowed parameters per Snow operation; unknown extras rejected.
_SNOW_REQUIRED: dict[str, tuple[str, ...]] = {
    "targets": (),
    "models": ("agent",),
    "daemon_status": (),
    "submit": ("agent",),
    "task_list": (),
    "task_show": ("task_id",),
    "task_cancel": ("task_id",),
    "task_pause": ("task_id",),
    "task_resume": ("task_id",),
    "task_delete": ("task_id",),
}

_SNOW_ALLOWED: dict[str, frozenset[str]] = {
    "targets": frozenset({"host"}),
    "models": frozenset({"agent", "host"}),
    "daemon_status": frozenset(),
    "submit": frozenset(
        {
            "agent",
            "task",
            "file",
            "title",
            "workflow",
            "host",
            "provider",
            "model",
            "reasoning",
            "fast",
        }
    ),
    "task_list": frozenset({"view", "limit", "cursor", "host"}),
    "task_show": frozenset({"task_id", "host"}),
    "task_cancel": frozenset({"task_id", "host"}),
    "task_pause": frozenset({"task_id", "host"}),
    "task_resume": frozenset({"task_id", "host"}),
    "task_delete": frozenset({"task_id", "host"}),
}


class _ToolFailure(Exception):
    """Internal signal carrying a tool-level error code and a safe message."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _error(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": {"code": code, "message": message}}


def _build_schemas() -> list[dict[str, Any]]:
    schemas: list[dict[str, Any]] = []
    for name in ("Skill", "SkillCreate", "Snow"):
        schemas.append(
            {
                "type": "function",
                "name": name,
                "description": _TOOL_DESCRIPTIONS[name],
                "parameters": {
                    "type": "object",
                    "properties": copy.deepcopy(_PARAM_SPECS[name]),
                    "required": list(_TOOL_REQUIRED.get(name, [])),
                    "additionalProperties": False,
                },
            }
        )
    return schemas


_TOOL_SCHEMAS = _build_schemas()
_SCHEMA_BY_NAME = {schema["name"]: schema for schema in _TOOL_SCHEMAS}


def _validate_params(schema: dict[str, Any], params: object) -> None:
    """Check raw tool params against the schema; raise ``invalid_params``."""
    if not isinstance(params, dict):
        raise _ToolFailure("invalid_params", "Tool parameters must be a JSON object.")
    parameters = schema["parameters"]
    properties: dict[str, Any] = parameters["properties"]
    for key in params:
        if key not in properties:
            raise _ToolFailure("invalid_params", f"Unknown parameter {key!r}.")
    for key in parameters["required"]:
        if key not in params:
            raise _ToolFailure("invalid_params", f"Missing required parameter {key!r}.")
    for key, spec in properties.items():
        if key not in params:
            continue
        value = params[key]
        kind = spec["type"]
        if kind == "string":
            if not isinstance(value, str):
                raise _ToolFailure("invalid_params", f"Parameter {key!r} must be a string.")
            if len(value) < spec["minLength"]:
                raise _ToolFailure(
                    "invalid_params",
                    f"Parameter {key!r} must be at least {spec['minLength']} character(s).",
                )
            if len(value) > spec["maxLength"]:
                raise _ToolFailure(
                    "invalid_params",
                    f"Parameter {key!r} must be at most {spec['maxLength']} characters.",
                )
        elif kind == "integer":
            if not isinstance(value, int) or isinstance(value, bool):
                raise _ToolFailure("invalid_params", f"Parameter {key!r} must be an integer.")
            if value < spec["minimum"] or value > spec["maximum"]:
                raise _ToolFailure(
                    "invalid_params",
                    f"Parameter {key!r} must be between {spec['minimum']}"
                    f" and {spec['maximum']}.",
                )
        elif kind == "boolean":
            if not isinstance(value, bool):
                raise _ToolFailure("invalid_params", f"Parameter {key!r} must be a boolean.")
        else:  # array
            if not isinstance(value, list):
                raise _ToolFailure("invalid_params", f"Parameter {key!r} must be an array.")



class SnowOps(Protocol):
    """The Snow capability operations the Snow tool executes.

    Implemented by :class:`snow_agent.core.services.ServiceSnowOps` and
    injected at construction, so this module never imports the service layer
    (keeping the capability graph acyclic). Each method returns the service
    result dict or raises :class:`~snow_agent.core.errors.SnowError`.
    """

    def targets(self, *, host: str) -> Any: ...

    def models(self, *, agent: str, host: str) -> Any: ...

    def daemon_status(self) -> Any: ...

    def submit(
        self,
        *,
        cwd: str,
        agent: str,
        host: str = "local",
        task: str | None = None,
        title: str | None = None,
        workflow: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        reasoning: str | None = None,
        fast: bool = False,
    ) -> Any: ...

    def task_list(
        self,
        *,
        host: str,
        view: str,
        limit: int | None,
        cursor: str | None,
    ) -> Any: ...

    def task_show(self, *, task_id: str, host: str) -> Any: ...

    def task_cancel(self, *, task_id: str, host: str) -> Any: ...

    def task_pause(self, *, task_id: str, host: str) -> Any: ...

    def task_resume(self, *, task_id: str, host: str) -> Any: ...

    def task_delete(self, *, task_id: str, host: str) -> Any: ...


class CapabilityTools:
    """The Skill / SkillCreate / Snow tools for one agent session."""

    def __init__(
        self,
        workspace: WorkspaceTools,
        config_dir: Path | None = None,
        snow_ops: SnowOps | None = None,
    ) -> None:
        self._workspace = workspace
        self._config_dir = config_dir
        self._snow_ops = snow_ops

    # ---- session plumbing -------------------------------------------------------

    @property
    def workspace_root(self) -> Path:
        """Resolved absolute workspace path used for project skills and submit."""
        return self._workspace.root

    def schemas(self) -> list[dict]:
        """JSON Schemas of Skill, SkillCreate and Snow (fresh copies)."""
        return copy.deepcopy(_TOOL_SCHEMAS)

    def interrupt(self) -> None:
        """Terminate the running Bash command (delegates to the workspace tools)."""
        self._workspace.interrupt()

    def list_skills(self) -> SkillCatalog:
        """Fresh discovery pass for the TUI and the Skill list tool."""
        return discover_skills(self._workspace.root, self._config_dir)

    def primer(self) -> str:
        """The session-start context block for the current skill catalog."""
        return session_primer(self.list_skills(), self._workspace.root)

    # ---- execution --------------------------------------------------------------

    def execute(self, name: str, params: dict) -> dict:
        """Run one capability tool call; always returns a result envelope."""
        if not isinstance(name, str) or name not in _SCHEMA_BY_NAME:
            result = _error("unknown_tool", f"Unknown tool {name!r}.")
        else:
            try:
                data = self._dispatch(name, params)
                result = {"ok": True, "data": data}
            except _ToolFailure as failure:
                result = _error(failure.code, failure.message)
            except SnowError as err:
                result = {
                    "ok": False,
                    "error": {
                        "code": err.code,
                        "message": err.message,
                        "next_steps": list(err.next_steps),
                    },
                }
            except OSError:
                result = _error(
                    "io_error", f"Tool {name} failed with an operating-system error."
                )
        if result["ok"]:
            log_event("agent_tool", tool=name, ok=True)
        else:
            log_event("agent_tool", tool=name, ok=False, code=result["error"]["code"])
        return result

    def _dispatch(self, name: str, params: dict) -> dict[str, Any]:
        _validate_params(_SCHEMA_BY_NAME[name], params)
        if name == "Skill":
            return self._skill(params)
        if name == "SkillCreate":
            return self._skill_create(params)
        return self._snow(params)

    # ---- Skill --------------------------------------------------------------------

    def _skill(self, params: dict) -> dict[str, Any]:
        name = params.get("name")
        catalog = self.list_skills()
        if not name:
            data: dict[str, Any] = {
                "skills": catalog.summaries(),
                "skipped": [
                    {"path": item.path, "reason": item.reason} for item in catalog.skipped
                ],
            }
            if data["skipped"]:
                data["note"] = (
                    "Skipped directories failed frontmatter or readability"
                    " checks and are not usable; other skills are unaffected."
                )
            return data
        entry = catalog.find(name)
        if entry is None:
            available = ", ".join(e.name for e in catalog.entries) or "(none)"
            raise _ToolFailure(
                "skill_not_found",
                f"No skill named {name!r} is currently discoverable;"
                f" available: {available}.",
            )
        file_param = params.get("file")
        if file_param:
            return {
                "name": entry.name,
                "source": entry.source,
                "file": file_param,
                "body": read_skill_file(entry, file_param),
            }
        return {
            "name": entry.name,
            "source": entry.source,
            "description": entry.description,
            "path": str(entry.path),
            "body": skill_body(entry),
            "files": companion_files(entry),
        }

    # ---- SkillCreate ----------------------------------------------------------------

    def _skill_create(self, params: dict) -> dict[str, Any]:
        files = params.get("files") or []
        for item in files:
            if not isinstance(item, dict):
                raise _ToolFailure(
                    "invalid_params", "Each entry of 'files' must be an object."
                )
        if len(params["content"].encode("utf-8")) > MAX_SKILL_WRITE_BYTES:
            raise _ToolFailure(
                "content_too_large",
                f"SKILL.md content exceeds the {MAX_SKILL_WRITE_BYTES}-byte limit.",
            )
        result = create_skill(
            target=params["target"],
            name=params["name"],
            content=params["content"],
            workspace=self._workspace.root,
            config_dir=self._config_dir,
            files=files,
        )
        if params["target"] == "project":
            # One ledger: project skill files join the workspace change
            # ledger as created, so a later Edit keeps reporting them as
            # created for the session.
            base = (Path(".agents") / "skills" / params["name"]).as_posix()
            for filename in result["files"]:
                self._workspace.record_change(f"{base}/{filename}", "created")
        return result

    # ---- Snow -----------------------------------------------------------------------

    def _snow(self, params: dict) -> dict[str, Any]:
        operation = params["operation"]
        if operation not in _SNOW_REQUIRED:
            raise _ToolFailure(
                "unknown_operation",
                f"Unknown Snow operation {operation!r}; use one of:"
                f" {', '.join(_SNOW_REQUIRED)}.",
            )
        extras = set(params) - {"operation"} - _SNOW_ALLOWED[operation]
        if extras:
            raise _ToolFailure(
                "invalid_params",
                f"Operation {operation!r} does not accept:"
                f" {', '.join(sorted(extras))}.",
            )
        missing = [key for key in _SNOW_REQUIRED[operation] if key not in params]
        if missing:
            raise _ToolFailure(
                "invalid_params",
                f"Operation {operation!r} requires: {', '.join(missing)}.",
            )
        host = params.get("host") or "local"
        if self._snow_ops is None:
            raise _ToolFailure(
                "snow_unavailable",
                "The Snow tool has no capability backend in this session.",
                next_steps=("Rebuild the session toolset with a SnowOps backend.",),
            )
        ops = self._snow_ops
        handlers: dict[str, Any] = {
            "targets": lambda: {"targets": ops.targets(host=host)},
            "models": lambda: {"catalog": ops.models(agent=params["agent"], host=host)},
            "daemon_status": lambda: {"daemon": ops.daemon_status()},
            "submit": lambda: {"submission": self._snow_submit(params, host)},
            "task_list": lambda: self._snow_task_list(params, host),
            "task_show": lambda: {"task": ops.task_show(task_id=params["task_id"], host=host)},
            "task_cancel": lambda: {
                "cancel": ops.task_cancel(task_id=params["task_id"], host=host)
            },
            "task_pause": lambda: {
                "pause": ops.task_pause(task_id=params["task_id"], host=host)
            },
            "task_resume": lambda: {
                "resume": ops.task_resume(task_id=params["task_id"], host=host)
            },
            "task_delete": lambda: {
                "delete": ops.task_delete(task_id=params["task_id"], host=host)
            },
        }
        return handlers[operation]()

    def _snow_submit(self, params: dict, host: str) -> dict[str, Any]:
        task = params.get("task")
        file_param = params.get("file")
        if (task is None) == (file_param is None):
            raise _ToolFailure(
                "invalid_params",
                "Submit needs exactly one of 'task' (plan text) or 'file'"
                " (workspace-relative plan file).",
            )
        if file_param is not None:
            task = self._read_plan_file(file_param)
        return self._snow_ops.submit(
            cwd=str(self._workspace.root),
            agent=params["agent"],
            host=host,
            task=task,
            title=params.get("title"),
            workflow=params.get("workflow"),
            provider=params.get("provider"),
            model=params.get("model"),
            reasoning=params.get("reasoning"),
            fast=bool(params.get("fast")),
        )  # type: ignore[union-attr]

    def _read_plan_file(self, relative: str) -> str:
        """Plan text from a workspace file through the guarded Read tool."""
        read = self._workspace.execute("Read", {"path": relative, "line_count": 2000})
        if not read.get("ok"):
            error = read.get("error", {})
            raise _ToolFailure(
                str(error.get("code", "not_found")),
                f"Cannot use {relative!r} as the plan file:"
                f" {error.get('message', 'unreadable')}",
            )
        data = read.get("data", {})
        if data.get("truncated"):
            raise _ToolFailure(
                "content_too_large",
                f"The plan file {relative!r} exceeds the single-file read limit;"
                " shorten it or submit the plan text directly.",
            )
        return "\n".join(line["text"] for line in data.get("lines", []))

    def _snow_task_list(self, params: dict, host: str) -> dict[str, Any]:
        result = self._snow_ops.task_list(  # type: ignore[union-attr]
            host=host,
            view=params.get("view") or "queue",
            limit=params.get("limit"),
            cursor=params.get("cursor"),
        )
        return {"tasks": result.get("tasks", []), "pagination": result.get("pagination")}


class AgentTools:
    """Composite toolset: workspace file tools, capability tools and web tools.

    Owns the single ``schemas`` / ``execute`` / ``changed_files`` /
    ``interrupt`` surface the agent loop consumes, plus the session-start
    primer. ``root`` keeps working so callers can treat it like a
    ``WorkspaceTools``.
    """

    def __init__(
        self,
        root: Path,
        *,
        config_dir: Path | None = None,
        snow_ops: SnowOps | None = None,
        model_config_path: Path | None = None,
        allowed: frozenset[str] | None = None,
    ) -> None:
        self._config_dir = resolve_config_dir(config_dir)
        self._snow_ops = snow_ops
        self.model_config_path = model_config_path
        self._allowed = allowed
        self._workspace = WorkspaceTools(root)
        self._capability = CapabilityTools(
            self._workspace, config_dir=config_dir, snow_ops=snow_ops
        )
        self._web = WebTools()

    @property
    def root(self) -> Path:
        """Resolved absolute path of the workspace directory."""
        return self._workspace.root

    @property
    def workspace(self) -> WorkspaceTools:
        """The workspace file tools (Glob/Grep/Read/Write)."""
        return self._workspace

    @property
    def capability(self) -> CapabilityTools:
        """The Skill / SkillCreate / Snow tools."""
        return self._capability

    @property
    def web(self) -> WebTools:
        """The WebFetch / WebSearch tools."""
        return self._web

    def _base_schemas(self) -> list[dict]:
        return self._workspace.schemas() + self._capability.schemas() + self._web.schemas()

    def allows(self, name: str) -> bool:
        return self._allowed is None or name in self._allowed

    def schemas(self) -> list[dict]:
        """Schemas of the synchronous tools allowed in this session."""
        return [schema for schema in self._base_schemas() if self.allows(schema["name"])]

    def load_subagent_roles(self) -> SubagentRoles:
        names = {schema["name"] for schema in self._base_schemas()}
        return load_subagent_roles(self._config_dir, names | {"Subagent"})

    def for_subagent(self, allowed: frozenset[str] | None) -> AgentTools:
        return AgentTools(
            self.root,
            config_dir=self._config_dir,
            snow_ops=self._snow_ops,
            model_config_path=self.model_config_path,
            allowed=allowed,
        )

    def execute(self, name: str, params: dict) -> dict:
        """Dispatch one tool call to its tool set; always returns a result envelope."""
        if isinstance(name, str) and not self.allows(name):
            self._workspace._set_last_display(None)
            return _error("unknown_tool", f"Unknown tool {name!r}.")
        if isinstance(name, str) and name in ("WebFetch", "WebSearch"):
            self._workspace._set_last_display(None)
            return self._web.execute(name, params)
        if isinstance(name, str) and name in ("Skill", "SkillCreate", "Snow"):
            self._workspace._set_last_display(None)
            return self._capability.execute(name, params)
        return self._workspace.execute(name, params)

    def take_last_display(self) -> dict[str, Any] | None:
        """Pop the display-only metadata recorded by the latest Write / Edit."""
        return self._workspace.take_last_display()

    def changed_files(self) -> tuple[FileChange, ...]:
        """Files changed this session, in first-change order, no duplicates.

        The workspace tools own the single ledger (Write, Edit and
        project-level SkillCreate all record there), so this is exactly the
        workspace ledger.
        """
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

    def list_skills(self) -> SkillCatalog:
        """Fresh discovery pass for the TUI and the Skill list tool."""
        return self._capability.list_skills()

    def primer(self) -> str:
        """The session-start context block (skills + tool guidance)."""
        if self._allowed is None:
            return self._capability.primer()
        return session_primer(self.list_skills(), self.root, allowed=self._allowed)


__all__ = [
    "AgentTools",
    "CapabilityTools",
    "MAX_SKILL_WRITE_BYTES",
]
