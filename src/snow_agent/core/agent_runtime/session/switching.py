"""Session, workspace and model switching for the shared agent runtime."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal

from ...agent_models import ModelEntry, ModelsConfig, ThinkingChoice
from ...agent_plan import AUTO, PLAN
from ...agent_prompt import DEFAULT_SYSTEM_PROMPT
from ...agent_session_codec import new_session_id
from ...agent_sessions import remember_model_selection
from ...errors import SnowError
from ..context import (
    ActivityState,
    EventHub,
    GoalState,
    InputState,
    ModelCatalog,
    RuntimeCapabilities,
    SessionBinding,
    TurnView,
)
from ..events import ModelChanged, RuntimeNote, SessionSwitched
from ..state import ModelSwitchResult, SessionInfo
from .assembly import (
    build_root_tools,
    call_session_factory,
    fresh_primer,
    make_session_info,
    resolve_session_factory,
    resolved_thinking,
)


class SessionSwitcher:
    """Model, new-session and resumed-session switching for one runtime."""

    def __init__(
        self,
        *,
        binding: SessionBinding,
        activity: ActivityState,
        goal: GoalState,
        inputs: InputState,
        view: TurnView,
        events: EventHub,
        capabilities: RuntimeCapabilities,
        session_factory: Callable[[], Callable[..., Any] | None],
        tools_factory: Callable[[Path, Path | None, bool], Any] | None,
        catalog: ModelCatalog,
        emit_state: Callable[[], None],
        check_allowed: Callable[[str], None],
        close_children: Callable[[], Awaitable[None]],
        close_idle_buddies: Callable[[], None],
        refresh_usage_snapshot: Callable[[], None],
        set_tools_mode: Callable[[str], None],
        terminate_all_background: Callable[..., None],
    ) -> None:
        self.binding = binding
        self.activity = activity
        self.goal = goal
        self.inputs = inputs
        self.view = view
        self.events = events
        self.capabilities = capabilities
        self.session_factory = session_factory
        self.tools_factory = tools_factory
        self.catalog = catalog
        self.emit_state = emit_state
        self.check_allowed = check_allowed
        self.close_children = close_children
        self.close_idle_buddies = close_idle_buddies
        self.refresh_usage_snapshot = refresh_usage_snapshot
        self.set_tools_mode = set_tools_mode
        self.terminate_all_background = terminate_all_background

    def switch_model(
        self,
        entry: ModelEntry,
        thinking: ThinkingChoice | None = None,
        *,
        remember_default: bool | None = None,
        entries: tuple[ModelEntry, ...] | None = None,
    ) -> ModelSwitchResult:
        """Switch active model and thinking intensity, syncing persistence and optional default."""
        if self.activity.turn_running:
            raise SnowError(
                "turn_in_progress",
                "Finish or cancel the current turn before switching models.",
            )
        if entries is not None:
            self.catalog.entries = tuple(entries)
        resolved = resolved_thinking(entry, thinking)
        if entry.id == self.binding.entry.id and resolved == self.binding.thinking:
            return ModelSwitchResult(
                changed=False, entry=self.binding.entry, thinking=self.binding.thinking
            )

        switch = getattr(self.binding.session, "switch_model", None)
        if callable(switch):
            switch(entry, thinking=resolved)
        else:
            self.binding.session = call_session_factory(
                resolve_session_factory(self.session_factory()),
                entry,
                self.binding.tools,
                primer=fresh_primer(self.binding.tools),
                thinking=resolved,
                session_id=self.binding.session_id,
                system_prompt=DEFAULT_SYSTEM_PROMPT,
                chat_rules=self.capabilities.chat_rules,
            )
            self.binding.bind_session_inbox()

        self.binding.entry = entry
        self.binding.thinking = resolved
        sync_error: SnowError | None = None
        if self.binding.persistence is not None:
            try:
                self.binding.persistence.sync_model(entry, resolved)
            except SnowError as err:
                sync_error = err
                self.events.emit_sync(
                    RuntimeNote(
                        self.binding.session_id,
                        f"session model sync failed [{err.code}]: {err.message}",
                        level="error",
                        error=err,
                    )
                )
            pending = self.binding.pending_request
            if pending is not None and pending.recovery is not None:
                try:
                    self.binding.persistence.save_pending(
                        replace(
                            pending,
                            recovery=replace(
                                pending.recovery,
                                retry_at=None,
                                short_attempts=0,
                                short_seconds=0,
                                deferred=(),
                            ),
                        )
                    )
                except SnowError as err:
                    sync_error = sync_error or err
                    self.events.emit_sync(
                        RuntimeNote(
                            self.binding.session_id,
                            f"session persist failed [{err.code}]: {err.message}",
                            level="error",
                            error=err,
                        )
                    )

        should_remember = (
            self.capabilities.remember_model_default
            if remember_default is None
            else remember_default
        )
        default_saved = False
        default_error: SnowError | None = None
        if should_remember and self.catalog.config_path is not None:
            try:
                remember_model_selection(self.catalog.config_path, entry.id, resolved)
            except SnowError as err:
                default_error = err
            else:
                default_saved = True
                self.catalog.default_model_id = entry.id

        self.refresh_usage_snapshot()
        self.binding.info = replace(self.binding.info, entry=entry, thinking=resolved)
        self.events.emit_sync(ModelChanged(self.binding.session_id, entry, resolved))
        self.emit_state()
        return ModelSwitchResult(
            changed=True,
            entry=entry,
            thinking=resolved,
            default_saved=default_saved,
            default_error=default_error,
            sync_error=sync_error,
        )

    def prepare_switch_to_new(
        self, *, workspace: Path | None = None, tools: Any = None
    ) -> tuple[Any, bool, str | None, Any]:
        """Validate and assemble a fresh session before releasing old locks or resources."""
        action = "switch projects" if workspace is not None else "switch sessions"
        self.check_allowed(action)

        new_tools = tools
        created_tools = False
        if new_tools is None and workspace is not None:
            if self.tools_factory is not None:
                new_tools = self.tools_factory(
                    Path(workspace), self.catalog.config_path, self.capabilities.interactive
                )
            else:
                new_tools = build_root_tools(
                    Path(workspace),
                    model_config_path=self.catalog.config_path,
                    interactive=self.capabilities.interactive,
                )
            created_tools = True

        target_tools = self.binding.tools if new_tools is None else new_tools
        next_session_id = (
            new_session_id() if self.binding.persistence is not None else None
        )
        prev_mode = self.binding.mode
        try:
            if new_tools is None:
                self.set_tools_mode(AUTO)
            new_session = call_session_factory(
                resolve_session_factory(self.session_factory()),
                self.binding.entry,
                target_tools,
                primer=fresh_primer(target_tools),
                thinking=self.binding.thinking,
                initial_history=(),
                session_id=next_session_id,
                system_prompt=DEFAULT_SYSTEM_PROMPT,
                chat_rules=self.capabilities.chat_rules,
            )
        except BaseException:
            if new_tools is None:
                self.set_tools_mode(prev_mode)
            if created_tools and new_tools is not None:
                close_fn = getattr(new_tools, "close", None)
                if callable(close_fn):
                    close_fn()
            raise
        return new_tools, created_tools, next_session_id, new_session

    def finalize_switch_to_new(
        self,
        *,
        workspace: Path | None,
        new_tools: Any,
        created_tools: bool,
        next_session_id: str | None,
        new_session: Any,
        kind: Literal["new", "project"] | None,
    ) -> SessionInfo:
        """Tear down old session resources and adopt the prepared new session."""
        prev_session_id = self.binding.session_id
        prev_persisted = bool(getattr(self.binding.persistence, "persisted", False))
        had_goal = self.goal.machine is not None
        old_tools = self.binding.tools
        old_owns_tools = self.binding.owns_tools

        self.close_idle_buddies()
        self.activity.invalidate()
        self.activity.clear_timer()
        self.activity.stopping = False
        self.binding.unbind_interaction(cancel=True)
        self.view.pending_interaction = None
        self.binding.unsubscribe_background()
        self.goal.clear()
        if new_tools is None:
            self.terminate_all_background(reset=True)
        else:
            self.terminate_all_background(reset=False)
            if old_owns_tools and old_tools is not None:
                close_fn = getattr(old_tools, "close", None)
                if callable(close_fn):
                    close_fn()
        target_worktree = (
            getattr(new_tools, "worktree", None) if new_tools is not None else self.binding.worktree
        )
        if self.binding.persistence is not None:
            new_root = getattr(new_tools, "root", workspace) if new_tools is not None else None
            self.binding.persistence.switch_to_new(
                session_id=next_session_id,
                workspace=Path(new_root) if new_root is not None else None,
                worktree=target_worktree,
            )
        if new_tools is not None:
            self.binding.adopt(new_session, tools=new_tools, owns_tools=created_tools)
        else:
            self.binding.adopt(new_session)
        self.binding.subscribe_background(self.activity.generation)
        self.binding.bind_interaction(
            self.activity.generation, interactive=self.capabilities.interactive
        )
        self.view.reset()
        self.inputs.inbox_paused = False
        self.inputs.notifications_paused = False
        self.binding.info = make_session_info(
            session=self.binding.session,
            persistence=self.binding.persistence,
            cwd=self.binding.cwd,
            entry=self.binding.entry,
            thinking=self.binding.thinking,
            resumed=False,
            worktree=target_worktree,
        )
        if not self.activity.closed:
            self.activity.phase = "idle"

        if had_goal:
            self.events.emit_sync(
                RuntimeNote(
                    self.binding.session_id, "goal cleared with session switch.", level="note"
                )
            )
        switch_kind: Literal["new", "project"] = (
            kind if kind is not None else ("project" if workspace is not None else "new")
        )
        self.events.emit_sync(
            SessionSwitched(
                session_id=self.binding.session_id,
                info=self.binding.info,
                previous_session_id=prev_session_id,
                previous_persisted=prev_persisted,
                kind=switch_kind,
            )
        )
        self.emit_state()
        return self.binding.info

    def prepare_switch_to_resumed(
        self, target_session_id: str, *, config: ModelsConfig | None = None
    ) -> Any:
        """Validate and lock the target session before touching the active session."""
        self.check_allowed("switch sessions")
        if self.binding.persistence is None:
            raise SnowError("session_unavailable", "Saved sessions are not available here.")
        models_cfg = (
            config
            if config is not None
            else ModelsConfig(
                entries=self.catalog.entries,
                default_id=self.catalog.default_model_id,
                config_path=self.catalog.config_path or Path("models.yaml"),
            )
        )
        return self.binding.persistence.resume_in_place(
            target_session_id,
            config=models_cfg,
            current_workspace=self.binding.cwd,
        )

    def finalize_switch_to_resumed(self, opened: Any) -> SessionInfo:
        """Tear down old session resources and adopt the resumed session."""
        prev_session_id = self.binding.info.session_id
        prev_persisted = self.binding.info.persisted
        had_goal = self.goal.machine is not None

        self.close_idle_buddies()
        self.activity.invalidate()
        self.activity.clear_timer()
        self.activity.stopping = False
        self.binding.unbind_interaction(cancel=True)
        self.view.pending_interaction = None
        self.binding.unsubscribe_background()
        self.goal.clear()
        self.terminate_all_background(reset=True)
        opened_wt = getattr(opened, "worktree", None)
        rebind_tools = getattr(self.binding.tools, "rebind_workspace", None)
        if opened_wt != self.binding.worktree and callable(rebind_tools):
            rebind_tools(Path(opened.cwd), worktree=opened_wt)
        pending = self.binding.pending_request
        target_mode = (
            PLAN
            if (pending is not None and pending.mode == PLAN and self.capabilities.plan_mode)
            else AUTO
        )
        self.set_tools_mode(target_mode)
        thinking = (
            opened.thinking
            if pending is not None
            else resolved_thinking(opened.entry, opened.thinking)
        )
        new_session = call_session_factory(
            resolve_session_factory(self.session_factory()),
            opened.entry,
            self.binding.tools,
            primer=fresh_primer(self.binding.tools),
            thinking=thinking,
            initial_history=tuple(opened.messages),
            session_id=self.binding.session_id,
            system_prompt=DEFAULT_SYSTEM_PROMPT,
            chat_rules=self.capabilities.chat_rules,
        )
        self.binding.adopt(new_session, entry=opened.entry, thinking=thinking)
        self.binding.subscribe_background(self.activity.generation)
        self.binding.bind_interaction(
            self.activity.generation, interactive=self.capabilities.interactive
        )
        self.view.reset()
        self.inputs.inbox_paused = False
        self.inputs.notifications_paused = False
        self.binding.info = make_session_info(
            session=self.binding.session,
            persistence=self.binding.persistence,
            cwd=self.binding.cwd,
            entry=opened.entry,
            thinking=thinking,
            resumed=True,
            turns=opened.turns,
            total_turns=opened.total_turns,
            model_fallback_from=opened.model_fallback_from,
            notes=opened.notes,
            worktree=opened_wt,
        )
        if not self.activity.closed:
            self.activity.phase = "idle"

        if had_goal:
            self.events.emit_sync(
                RuntimeNote(
                    self.binding.session_id, "goal cleared with session switch.", level="note"
                )
            )
        self.events.emit_sync(
            SessionSwitched(
                session_id=self.binding.session_id,
                info=self.binding.info,
                previous_session_id=prev_session_id,
                previous_persisted=prev_persisted,
                kind="resume",
            )
        )
        self.emit_state()
        return self.binding.info

    async def to_new(
        self,
        *,
        workspace: Path | None = None,
        tools: Any = None,
        kind: Literal["new", "project"] | None = None,
    ) -> SessionInfo:
        new_tools, created, next_id, new_session = self.prepare_switch_to_new(
            workspace=workspace, tools=tools
        )
        if self.binding.has_running_subagents or self.activity.side_tasks:
            self.activity.phase = "switching"
            try:
                await self.close_children()
            except BaseException:
                if not self.activity.closed:
                    self.activity.phase = "idle"
                raise
        return self.finalize_switch_to_new(
            workspace=workspace,
            new_tools=new_tools,
            created_tools=created,
            next_session_id=next_id,
            new_session=new_session,
            kind=kind,
        )

    def request_to_new(
        self,
        *,
        workspace: Path | None = None,
        tools: Any = None,
        kind: Literal["new", "project"] | None = None,
        on_done: Callable[[SessionInfo], None] | None = None,
    ) -> SessionInfo | None:
        new_tools, created, next_id, new_session = self.prepare_switch_to_new(
            workspace=workspace, tools=tools
        )
        if not self.binding.has_running_subagents and not self.activity.side_tasks:
            info = self.finalize_switch_to_new(
                workspace=workspace,
                new_tools=new_tools,
                created_tools=created,
                next_session_id=next_id,
                new_session=new_session,
                kind=kind,
            )
            if on_done is not None:
                on_done(info)
            return info
        self._defer_switch_after_children(
            lambda: self.finalize_switch_to_new(
                workspace=workspace,
                new_tools=new_tools,
                created_tools=created,
                next_session_id=next_id,
                new_session=new_session,
                kind=kind,
            ),
            on_done=on_done,
            cleanup_on_abort=(
                (lambda: getattr(new_tools, "close", lambda: None)()) if created else None
            ),
        )
        return None

    async def to_resumed(
        self, target_session_id: str, *, config: ModelsConfig | None = None
    ) -> SessionInfo:
        opened = self.prepare_switch_to_resumed(target_session_id, config=config)
        if self.binding.has_running_subagents or self.activity.side_tasks:
            self.activity.phase = "switching"
            try:
                await self.close_children()
            except BaseException:
                if not self.activity.closed:
                    self.activity.phase = "idle"
                raise
        return self.finalize_switch_to_resumed(opened)

    def request_to_resumed(
        self,
        target_session_id: str,
        *,
        config: ModelsConfig | None = None,
        on_done: Callable[[SessionInfo], None] | None = None,
    ) -> SessionInfo | None:
        opened = self.prepare_switch_to_resumed(target_session_id, config=config)
        if not self.binding.has_running_subagents and not self.activity.side_tasks:
            info = self.finalize_switch_to_resumed(opened)
            if on_done is not None:
                on_done(info)
            return info
        self._defer_switch_after_children(
            lambda: self.finalize_switch_to_resumed(opened), on_done=on_done
        )
        return None

    def _defer_switch_after_children(
        self,
        finalize: Callable[[], SessionInfo],
        *,
        on_done: Callable[[SessionInfo], None] | None = None,
        cleanup_on_abort: Callable[[], None] | None = None,
    ) -> None:
        run_id = self.activity.begin("switching", self.view)
        self.emit_state()
        gen = self.activity.generation

        async def _finish() -> None:
            try:
                await self.close_children()
            finally:
                self.activity.release(run_id, gen)
            if self.activity.closed or self.activity.closing or gen != self.activity.generation:
                if cleanup_on_abort is not None:
                    cleanup_on_abort()
                return
            info = finalize()
            if on_done is not None:
                on_done(info)

        self.activity.launch_task(_finish())


__all__ = [
    "SessionSwitcher",
]
