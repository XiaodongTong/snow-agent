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

The toolset also carries the session :dfn:`mode`. ``Auto`` is the regular
tool set. ``Plan`` is read-only: only the exploration and web tools, plus the
two Plan-only tools (``AskUserQuestion`` and ``SubmitPlan``) when a host is
attached to answer them. Both layers follow the mode: a tool outside it is
missing from :meth:`AgentTools.schemas` and refused by
:meth:`AgentTools.execute` if the model calls it anyway.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from pathlib import Path
from typing import Any

from . import platform_proc as pp
from .agent_plan import (
    AUTO,
    INTERACTIVE_SCHEMAS,
    MODES,
    PLAN,
    PLAN_TOOL,
    PLAN_TOOL_NAMES,
    QUESTION_TOOL,
    READ_ONLY_TOOLS,
    InteractionChannel,
    InteractionUnavailable,
    InvalidParams,
    answer_result,
    parse_plan,
    parse_questions,
)
from .agent_project_instructions import ProjectInstructions
from .agent_search import HistoryView
from .agent_shell import fit_bash_notes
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
from .agent_tool_schemas import HISTORY_SCHEMAS, TASK_STOP_SCHEMA
from .agent_tools import FileChange, WorkspaceTools
from .agent_web_tools import WebTools
from .agent_worktree import (
    ENTER_WORKTREE_SCHEMA,
    ENTER_WORKTREE_TOOL,
    WorktreeContext,
    check_worktree_write_boundary,
    enter_worktree_result,
    format_worktree_primer,
    parse_enter_worktree,
    preview_enter_worktree,
    worktree_unset_env,
)
from .config import resolve_config_dir
from .errors import SnowError
from .logutil import log_event


def _error(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": {"code": code, "message": message}}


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

    ``mode`` is the session mode (``auto`` or ``plan``). ``interactive``
    decides whether this toolset has an :attr:`interaction` channel at all:
    subagent toolsets are built without one, so the Plan-only tools cannot
    appear in a subagent whatever is bound elsewhere.
    """

    def __init__(
        self,
        root: Path,
        *,
        config_dir: Path | None = None,
        model_config_path: Path | None = None,
        allowed: frozenset[str] | None = None,
        excluded_skills: Collection[SkillExclusion] = (),
        mode: str = AUTO,
        interactive: bool = True,
        history_view: HistoryView | None = None,
        worktree: WorktreeContext | None = None,
    ) -> None:
        self._config_dir = resolve_config_dir(config_dir)
        self.model_config_path = model_config_path
        self._allowed = allowed
        self._mode = mode
        self.run_commands: tuple[str, ...] | None = None
        # ``None`` where no user can answer; a bound channel is what lets
        # Plan mode offer AskUserQuestion and SubmitPlan.
        self.interaction: InteractionChannel | None = (
            InteractionChannel() if interactive else None
        )
        self._excluded_skills = _merge_exclusions(excluded_skills)
        self._history_view = history_view
        self._turn_token: object | None = None
        self._worktree: WorktreeContext | None = worktree
        self._worktree_switch_blocker: Callable[[], str | None] | None = None
        self._workspace = WorkspaceTools(
            root, read_guard=self._check_read_allowed, history_view=history_view,
            config_dir=self._config_dir,
        )
        self.project = ProjectInstructions(self._workspace.root)
        self._workspace.set_instruction_hooks(self._authorize_write, self.project.scope_note)
        self._apply_worktree_env()
        self._web = WebTools(self._config_dir)

    def set_worktree_switch_blocker(self, blocker: Callable[[], str | None] | None) -> None:
        """Register a read-only runtime guard checked before parking ``EnterWorktree``."""
        self._worktree_switch_blocker = blocker

    def _authorize_write(self, target: Path) -> tuple[str, str] | None:
        blocked = check_worktree_write_boundary(target, self._worktree)
        if blocked is not None:
            return blocked
        return self.project.authorize(target)

    def _apply_worktree_env(self) -> None:
        if self._worktree is not None:
            self._workspace.set_env(self._worktree.env_vars())
        else:
            self._workspace.set_env(worktree_unset_env())

    def rebind_workspace(
        self, target_cwd: Path, *, worktree: WorktreeContext | None = None
    ) -> Path:
        """Rebind workspace tools in-place while preserving this toolset, interaction channel
        and background manager subscriptions."""
        new_workspace = WorkspaceTools(
            target_cwd,
            background=self._workspace.background,
            read_guard=self._check_read_allowed,
            history_view=self._history_view,
            config_dir=self._config_dir,
        )
        new_project = ProjectInstructions(new_workspace.root)
        new_workspace.set_turn_token(self._turn_token)
        self._worktree = worktree
        self._workspace = new_workspace
        self.project = new_project
        self._workspace.set_instruction_hooks(self._authorize_write, self.project.scope_note)
        self._apply_worktree_env()
        return self.root

    def reset_project(self) -> None:
        """Drop instruction chains so a new session on this toolset starts clean."""
        self.project.reset()

    @property
    def root(self) -> Path:
        """Resolved absolute path of the workspace directory."""
        return self._workspace.root

    @property
    def worktree(self) -> WorktreeContext | None:
        """Active git worktree isolation context, or ``None``."""
        return self._worktree

    @property
    def config_dir(self) -> Path:
        """Configuration directory owning skills, web config, and managed worktrees."""
        return self._config_dir

    @property
    def mode(self) -> str:
        """The session mode: ``auto`` (the full tool set) or ``plan`` (read-only)."""
        return self._mode

    def set_mode(self, mode: str) -> None:
        """Switch the session mode; takes effect on the next schema list and call."""
        if mode not in MODES:
            raise SnowError(
                "invalid_arguments",
                f"Unknown session mode {mode!r}.",
                next_steps=(f"Use one of: {', '.join(MODES)}.",),
            )
        self._mode = mode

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
        """Whether ``name`` belongs to this toolset's mode and allow-list.

        The allow-list is the caller's; the mode then decides: Plan keeps the
        read-only tools and ``Subagent``, and is the only mode that includes
        the two interactive tools, which additionally need an attached host.
        ``EnterWorktree`` is exposed only in interactive Auto mode outside a
        managed worktree.
        """
        if self._allowed is not None and name not in self._allowed:
            return False
        if not isinstance(name, str):
            return True
        if name in INTERACTIVE_SCHEMAS:
            return self._interactive()
        if name == ENTER_WORKTREE_TOOL:
            return self._can_enter_worktree()
        if name == "TaskStop":
            return self.run_commands is not None and self.allows("Bash")
        return self._mode != PLAN or name in PLAN_TOOL_NAMES

    def _interactive(self) -> bool:
        """Whether the Plan-only tools are on: Plan mode with a host that can answer."""
        channel = self.interaction
        return self._mode == PLAN and channel is not None and channel.attached

    def _can_enter_worktree(self) -> bool:
        """Whether ``EnterWorktree`` is offered: interactive Auto mode, not in a worktree."""
        channel = self.interaction
        return (
            self._mode == AUTO
            and channel is not None
            and channel.attached
            and self._worktree is None
            and (self._allowed is None or ENTER_WORKTREE_TOOL in self._allowed)
        )

    def schemas(self, *, history: bool = False) -> list[dict]:
        """Schemas of the synchronous tools allowed in this session."""
        schemas = [schema for schema in self._base_schemas() if self.allows(schema["name"])]
        if history:
            schemas.extend(schema for name, schema in HISTORY_SCHEMAS.items() if self.allows(name))
        if self._interactive():
            schemas.extend(INTERACTIVE_SCHEMAS[name] for name in (QUESTION_TOOL, PLAN_TOOL))
        if self._can_enter_worktree():
            schemas.append(ENTER_WORKTREE_SCHEMA)
        if self.allows("TaskStop"):
            # Keep the eligible IDs local to this request. A later call in
            # the same batch cannot guess the ID of a newly started command.
            self.run_commands = tuple(cmd.command_id for cmd in self.background.running_commands())
            schemas.append(TASK_STOP_SCHEMA)
        return schemas

    def _worker_tool_names(self) -> frozenset[str]:
        return frozenset(schema["name"] for schema in self._base_schemas())

    def load_subagent_roles(self) -> SubagentRoles:
        return load_subagent_roles(self._config_dir, self._worker_tool_names())

    def for_subagent(
        self,
        allowed: frozenset[str] | None,
        *,
        excluded_skills: Collection[SkillExclusion] = (),
        root: Path | None = None,
        worktree: WorktreeContext | None = None,
    ) -> AgentTools:
        worker_names = self._worker_tool_names()
        effective = worker_names if allowed is None else (frozenset(allowed) & worker_names)
        if self._mode == PLAN:
            # A subagent of a Plan session stays read-only, whatever its role grants.
            effective &= READ_ONLY_TOOLS
        effective_root = self.root if root is None else root
        effective_worktree = (
            self._worktree if (root is None and worktree is None) else worktree
        )
        return AgentTools(
            effective_root,
            config_dir=self._config_dir,
            model_config_path=self.model_config_path,
            allowed=effective,
            excluded_skills=_merge_exclusions(
                self._excluded_skills, SUBAGENT_EXCLUDED_SKILLS, excluded_skills
            ),
            interactive=False,
            worktree=effective_worktree,
        )

    def _check_read_allowed(self, target: Path) -> tuple[str, str] | None:
        if not self._excluded_skills:
            return None
        entry = self.list_skills().excluded_target(target)
        if entry:
            return (
                "skill_not_allowed",
                f"Skill {entry.name!r} ({entry.source}) is not available in this session.",
            )
        return None

    def execute(self, name: str, params: dict) -> dict:
        """Dispatch one tool call to its tool set; always returns a result envelope."""
        if isinstance(name, str) and name in INTERACTIVE_SCHEMAS:
            self._workspace._set_last_display(None)
            return self._execute_interaction(name, params)
        if isinstance(name, str) and name == ENTER_WORKTREE_TOOL:
            self._workspace._set_last_display(None)
            return self._execute_enter_worktree(params)
        if isinstance(name, str) and not self.allows(name):
            self._workspace._set_last_display(None)
            if self._mode == PLAN and name not in PLAN_TOOL_NAMES:
                return _error(
                    "tool_not_allowed",
                    f"Tool {name!r} cannot change the workspace or run commands in"
                    " Plan mode; only the user can switch to Auto mode.",
                )
            return _error(
                "unknown_tool",
                f"Unknown tool {name!r}. Available tools:"
                f" {', '.join(schema['name'] for schema in self.schemas())}.",
            )
        if isinstance(name, str) and name in ("WebFetch", "WebSearch"):
            self._workspace._set_last_display(None)
            return self._web.execute(name, params)
        if name == "TaskStop":
            return self._stop_task(params)
        result = self._workspace.execute(name, params)
        if (
            name == "Bash" and self.allows("TaskStop")
            and result.get("data", {}).get("backgrounded")
        ):
            data = result["data"]
            hint = (
                f"Background limit: {data['hard_timeout_seconds']}s from handoff."
                f" Use TaskStop with task_id {data['command_id']} if no longer needed."
                " Otherwise end your turn when ready and Snow will wait for the result."
            )
            result["note"] = " ".join(filter(None, (result.get("note"), hint)))
            fit_bash_notes(result)
        return result

    def _stop_task(self, params: dict) -> dict:
        if (
            not isinstance(params, dict)
            or set(params) != {"task_id"}
            or not isinstance(params["task_id"], str)
        ):
            return _error("invalid_params", "Specify one background task_id.")
        task_id = params["task_id"]
        if not self.run_commands or task_id not in self.run_commands:
            return _error("not_found", "No running background task with this ID in the request.")
        info = self.background.stop_for_model(task_id)
        if info is None:
            return _error("not_found", "This background task has ended or is already stopping.")
        log_event("agent_bg_stop", command_id=task_id, pid=info.pid, status=info.status)
        return {"ok": True, "data": {"task_id": task_id, "status": info.status}}

    def _execute_enter_worktree(self, params: dict) -> dict[str, Any]:
        """Run read-only pre-checks for ``EnterWorktree``, then park for user approval."""
        if self._mode == PLAN:
            return _error(
                "tool_not_allowed",
                f"Tool {ENTER_WORKTREE_TOOL!r} cannot change the workspace or enter a worktree"
                " in Plan mode; only the user can switch to Auto mode.",
            )
        channel = self.interaction
        if (
            channel is None
            or not channel.attached
            or (self._allowed is not None and ENTER_WORKTREE_TOOL not in self._allowed)
        ):
            return _error("unknown_tool", f"Unknown tool {ENTER_WORKTREE_TOOL!r}.")
        if self._worktree is not None:
            return _error(
                "worktree_already_active",
                f"This session is already isolated in worktree {self._worktree.name!r}"
                f" ({self._worktree.worktree_path}).",
            )
        try:
            args = parse_enter_worktree(params)
        except InvalidParams as err:
            return _error("invalid_params", str(err))
        if self.background.has_running or self.background.has_pending_deliveries:
            return _error(
                "worktree_switch_blocked",
                "Cannot enter worktree while background commands or subagents are running"
                " or pending delivery.",
            )
        if self._worktree_switch_blocker is not None:
            blocked_msg = self._worktree_switch_blocker()
            if blocked_msg:
                return _error("worktree_switch_blocked", blocked_msg)
        try:
            preview = preview_enter_worktree(
                self.root,
                name=args.name,
                base_ref=args.base_ref,
                config_dir=self._config_dir,
            )
        except SnowError as err:
            return _error(err.code, err.message)
        preview["short_commit"] = preview["base_short"]
        preview["exists"] = preview["attaching"]
        preview["reason"] = args.reason
        try:
            answer = channel.wait(ENTER_WORKTREE_TOOL, worktree=preview)
        except InteractionUnavailable as err:
            return _error("interaction_unavailable", str(err))
        return enter_worktree_result(answer)

    def _execute_interaction(self, name: str, params: dict) -> dict[str, Any]:
        """Run AskUserQuestion or SubmitPlan: park until the host answers.

        Refused like any tool outside the session when the mode or an attached
        host is missing; malformed arguments return before anything is shown.
        """
        channel = self.interaction
        if channel is None or not self._interactive():
            return _error("unknown_tool", f"Unknown tool {name!r}.")
        try:
            if name == QUESTION_TOOL:
                payload: dict[str, Any] = {"questions": parse_questions(params)}
            else:
                plan, suggested_path = parse_plan(params)
                payload = {"plan": plan, "suggested_path": suggested_path}
            # ``answer`` is None when the turn was interrupted while parked.
            answer = channel.wait(name, **payload)
        except InvalidParams as err:
            return _error("invalid_params", str(err))
        except InteractionUnavailable as err:
            return _error("interaction_unavailable", str(err))
        return answer_result(name, answer)

    def take_last_display(self) -> dict[str, Any] | None:
        """Pop the display-only metadata recorded by the latest Write / Edit."""
        return self._workspace.take_last_display()

    def changed_files(self) -> tuple[FileChange, ...]:
        """Files changed this session, in first-change order, no duplicates."""
        return self._workspace.changed_files()

    def interrupt(self) -> None:
        """Stop what is running: the Bash process group, the web calls and a
        parked question; idle no-op."""
        self._workspace.interrupt()
        self._web.interrupt()
        if self.interaction is not None:
            self.interaction.cancel()

    @property
    def background(self) -> Any:
        """Background Bash command manager bound to the workspace tools."""
        return self._workspace.background

    def set_turn_token(self, token: object | None) -> None:
        """Tag foreground Bash calls with the running turn token."""
        self._turn_token = token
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
        if not text.startswith("/"):
            return None
        return skill_invocation(self.list_skills(), text)

    def primer(self) -> str:
        """The session-start context block: workspace, optional worktree and skill summaries."""
        base = session_primer(self.list_skills(), self.root)
        if pp.WINDOWS and self.allows("Bash"):
            base += "\n\nBash runs on " + pp.POWERSHELL_HINT
        if self._worktree is None or not self._worktree.managed:
            return base
        section = format_worktree_primer(self._worktree)
        first, sep, rest = base.partition("\n")
        return f"{first}\n\n{section}{sep}{rest}" if sep else f"{first}\n\n{section}"


__all__ = ["AgentTools"]
