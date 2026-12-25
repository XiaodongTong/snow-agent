"""In-place git worktree entry and exit orchestration for :mod:`agent_runtime`."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from ...agent_plan import InteractionRequest
from ...agent_rules import chat_rules as load_chat_rules
from ...agent_worktree import (
    EnsuredWorktree,
    WorktreeContext,
    ensure_worktree,
    find_worktree_by_path,
    generate_worktree_name,
    inspect_worktree,
    remove_worktree,
)
from ...errors import SnowError
from ..context import ActivityState, EventHub, GoalState, InputState, SessionBinding
from ..events import RuntimeNote, WorktreeChanged
from ..state import RuntimeCapabilities, SessionInfo
from .assembly import fresh_primer


@dataclass
class WorktreeController:
    """Enter and exit isolated git worktrees in-place while preserving the live session."""

    binding: SessionBinding
    activity: ActivityState
    goal: GoalState
    inputs: InputState
    events: EventHub
    capabilities: RuntimeCapabilities
    emit_state: Callable[[], None]
    check_allowed: Callable[[str], None]
    close_idle_buddies: Callable[[], None]
    refresh_usage_snapshot: Callable[[], None]

    def __post_init__(self) -> None:
        self.binding.bind_worktree_blocker(self._active_tool_blocker)

    def _active_tool_blocker(self) -> str | None:
        if self.binding.has_running_subagents:
            return "Cannot enter worktree while subagents are running."
        if self.goal.machine is not None:
            return "Cannot enter worktree while a Goal is active or paused."
        return None

    def _config_dir(self) -> Path | None:
        persistence = self.binding.persistence
        store = getattr(persistence, "store", None) if persistence is not None else None
        base_dir = getattr(store, "base_dir", None) if store is not None else None
        return base_dir if isinstance(base_dir, Path) else None

    def _check_preconditions(self, *, action: str, allow_during_turn: bool) -> None:
        if self.activity.closed or self.activity.closing or self.activity.phase == "switching":
            raise SnowError(
                "worktree_switch_blocked",
                f"Cannot {action} while the runtime is switching or closing.",
            )
        if not allow_during_turn:
            self.check_allowed(action)
        if self.binding.has_background_work():
            raise SnowError(
                "worktree_switch_blocked",
                f"Cannot {action} while background Bash commands are running or pending delivery.",
                next_steps=(
                    "Stop or wait for background commands to finish before switching worktrees.",
                ),
            )
        if self.binding.has_running_subagents:
            raise SnowError(
                "worktree_switch_blocked",
                f"Cannot {action} while subagents are running.",
                next_steps=("Wait for running subagents to finish before switching worktrees.",),
            )
        if self.goal.machine is not None:
            raise SnowError(
                "worktree_switch_blocked",
                f"Cannot {action} while a Goal is active or paused.",
                next_steps=(
                    "Finish or clear the Goal ('/goal clear') before switching worktrees.",
                ),
            )

    def _apply_rebind(
        self,
        target_cwd: Path,
        worktree: WorktreeContext | None,
        *,
        action: Literal["entered", "exited"],
    ) -> SessionInfo:
        previous_cwd = self.binding.cwd
        rebind_tools = getattr(self.binding.tools, "rebind_workspace", None)
        if not callable(rebind_tools):
            raise SnowError(
                "worktree_switch_blocked",
                "Active toolset does not support in-place workspace rebinding.",
            )
        self.close_idle_buddies()
        self.binding.unsubscribe_background()
        try:
            rebind_tools(target_cwd, worktree=worktree)
        except BaseException:
            self.binding.subscribe_background(self.activity.generation)
            raise
        self.binding.subscribe_background(self.activity.generation)

        new_primer = fresh_primer(self.binding.tools)
        rule_loader = (
            (lambda: load_chat_rules(target_cwd)) if self.capabilities.chat_rules else None
        )
        rebind_session = getattr(self.binding.session, "rebind_workspace", None)
        if callable(rebind_session):
            rebind_session(
                primer=new_primer,
                workspace_root=target_cwd,
                rule_loader=rule_loader,
            )

        persistence = self.binding.persistence
        if persistence is not None:
            update_ws = getattr(persistence, "update_workspace", None)
            if callable(update_ws):
                update_ws(target_cwd, worktree)

        resolved_cwd = target_cwd.resolve()
        self.binding.info = replace(self.binding.info, cwd=resolved_cwd, worktree=worktree)
        self.refresh_usage_snapshot()
        self.events.emit_sync(
            WorktreeChanged(
                session_id=self.binding.session_id,
                cwd=resolved_cwd,
                worktree=worktree,
                previous_cwd=previous_cwd,
                action=action,
            )
        )
        self.emit_state()
        return self.binding.info

    def _enter_impl(
        self, name: str | None = None, *, base_ref: str | None = None
    ) -> EnsuredWorktree:
        current = self.binding.worktree
        if current is not None and current.managed:
            raise SnowError(
                "worktree_conflict",
                f"Session is already isolated in worktree {current.name!r}.",
                next_steps=("Exit the current worktree before entering another one.",),
            )
        slug = name if name is not None else generate_worktree_name()
        ensured = ensure_worktree(
            self.binding.cwd,
            slug,
            base_ref=base_ref,
            config_dir=self._config_dir(),
            owner_kind="session",
            owner_id=self.binding.session_id,
        )
        self._apply_rebind(ensured.effective_cwd, ensured.context, action="entered")
        return ensured

    def enter_worktree(
        self, name: str | None = None, *, base_ref: str | None = None
    ) -> EnsuredWorktree:
        """Create or attach a managed worktree while idle and switch into it in-place."""
        self._check_preconditions(action="enter worktree", allow_during_turn=False)
        return self._enter_impl(name, base_ref=base_ref)

    def enter_for_tool(
        self, name: str | None = None, *, base_ref: str | None = None
    ) -> EnsuredWorktree:
        """Enter a managed worktree while the turn is parked on ``InteractionChannel``."""
        self._check_preconditions(action="enter worktree", allow_during_turn=True)
        return self._enter_impl(name, base_ref=base_ref)

    def handle_interaction(
        self, pending: InteractionRequest, raw: dict[str, Any]
    ) -> dict[str, Any]:
        """Resolve a parked ``EnterWorktree`` confirmation response from the host."""
        if not raw.get("approved"):
            status = raw.get("status")
            return {
                "approved": False,
                "status": status if isinstance(status, str) and status else "rejected",
            }
        preview = pending.worktree if isinstance(pending.worktree, dict) else {}
        req_name = raw.get("name")
        name = (
            req_name.strip()
            if isinstance(req_name, str) and req_name.strip()
            else preview.get("name")
        )
        req_base = raw.get("base_ref")
        base_ref = (
            req_base.strip()
            if isinstance(req_base, str) and req_base.strip()
            else preview.get("base_ref")
        )
        if base_ref == "HEAD" and preview.get("attaching"):
            base_ref = None
        try:
            ensured = self.enter_for_tool(name=name, base_ref=base_ref)
        except SnowError as err:
            self.events.emit_sync(
                RuntimeNote(
                    self.binding.session_id,
                    f"worktree enter failed [{err.code}]: {err.message}",
                    level="error",
                    error=err,
                )
            )
            return {"approved": False, "error": {"code": err.code, "message": err.message}}
        wt_info = ensured.context.to_dict()
        wt_info["effective_cwd"] = str(ensured.effective_cwd)
        wt_info["created"] = ensured.created
        wt_info["dirty_origin"] = ensured.dirty_origin
        return {"approved": True, "worktree": wt_info}

    def exit_worktree(self, *, remove: bool = False) -> dict[str, Any]:
        """Leave the active managed worktree back to its origin workspace in-place."""
        self._check_preconditions(action="exit worktree", allow_during_turn=False)
        current = self.binding.worktree
        if current is None or not current.managed:
            raise SnowError(
                "worktree_not_active",
                "Current session is not in a managed worktree.",
                next_steps=("Use '/worktree enter [name]' to enter an isolated worktree.",),
            )
        target = current.origin_cwd if current.origin_cwd.is_dir() else current.origin_repo_root
        if not target.is_dir():
            raise SnowError(
                "invalid_workspace",
                f"Origin directory {target} no longer exists on disk.",
                next_steps=("Switch to another workspace with '/project'.",),
            )
        self._apply_rebind(target, None, action="exited")

        removed = False
        branch_deleted = False
        kept_reason: str | None = None
        if remove:
            cfg = self._config_dir()
            meta = find_worktree_by_path(current.worktree_path, config_dir=cfg)
            if meta is None:
                kept_reason = "worktree metadata was not found"
            else:
                status = inspect_worktree(meta, config_dir=cfg)
                if status.active_session_ids:
                    kept_reason = (
                        "worktree is still held by active session(s): "
                        + ", ".join(status.active_session_ids)
                    )
                elif status.dirty or status.ahead_commits > 0:
                    reasons: list[str] = []
                    if status.dirty:
                        reasons.append("uncommitted changes")
                    if status.ahead_commits > 0:
                        reasons.append(f"{status.ahead_commits} commit(s) ahead of base")
                    kept_reason = "kept because worktree has " + " and ".join(reasons)
                else:
                    res = remove_worktree(
                        target, current.name, force=False, delete_branch=True, config_dir=cfg
                    )
                    removed = bool(res.get("removed"))
                    branch_deleted = bool(res.get("branch_deleted"))
        return {
            "exited": True,
            "name": current.name,
            "branch": current.branch,
            "worktree_path": str(current.worktree_path),
            "cwd": str(self.binding.cwd),
            "removed": removed,
            "branch_deleted": branch_deleted,
            "kept_reason": kept_reason,
        }


__all__ = ["WorktreeController"]
