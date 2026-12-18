"""Session, workspace and model switching helpers for :class:`AgentRuntime`."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal

from ..agent_models import ModelEntry, ModelsConfig, ThinkingChoice
from ..agent_plan import AUTO, PLAN
from ..agent_prompt import DEFAULT_SYSTEM_PROMPT
from ..agent_session_codec import new_session_id
from ..agent_sessions import remember_model_selection
from ..errors import SnowError
from .assembly import (
    build_root_tools,
    call_session_factory,
    make_session_info,
    resolved_thinking,
)
from .events import ModelChanged, RuntimeNote, SessionSwitched
from .state import ModelSwitchResult, SessionInfo


def switch_model(
    rt: Any,
    entry: ModelEntry,
    thinking: ThinkingChoice | None = None,
    *,
    remember_default: bool | None = None,
    entries: tuple[ModelEntry, ...] | None = None,
) -> ModelSwitchResult:
    """Switch active model and thinking intensity, syncing persistence and optional default."""
    if rt.turn_running:
        raise SnowError(
            "turn_in_progress",
            "Finish or cancel the current turn before switching models.",
        )
    if entries is not None:
        rt._entries = tuple(entries)
    resolved = resolved_thinking(entry, thinking)
    if entry.id == rt._entry.id and resolved == rt._thinking:
        return ModelSwitchResult(changed=False, entry=rt._entry, thinking=rt._thinking)

    switch = getattr(rt._session, "switch_model", None)
    if callable(switch):
        switch(entry, thinking=resolved)
    else:
        rt._session = call_session_factory(
            rt._session_factory,
            entry,
            rt._tools,
            primer=rt._fresh_primer(rt._tools),
            thinking=resolved,
            session_id=rt.session_id,
            system_prompt=DEFAULT_SYSTEM_PROMPT,
            chat_rules=rt.capabilities.chat_rules,
        )
        rt._bind_session_inbox()

    rt._entry = entry
    rt._thinking = resolved
    sync_error: SnowError | None = None
    if rt._persistence is not None:
        try:
            rt._persistence.sync_model(entry, resolved)
        except SnowError as err:
            sync_error = err
            rt._emit_sync(
                RuntimeNote(
                    rt.session_id,
                    f"session model sync failed [{err.code}]: {err.message}",
                    level="error",
                    error=err,
                )
            )
        pending = rt.pending_request
        if pending is not None:
            try:
                rt._persistence.save_pending(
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
                rt._emit_sync(
                    RuntimeNote(
                        rt.session_id,
                        f"session persist failed [{err.code}]: {err.message}",
                        level="error",
                        error=err,
                    )
                )

    should_remember = (
        rt.capabilities.remember_model_default
        if remember_default is None
        else remember_default
    )
    default_saved = False
    default_error: SnowError | None = None
    if should_remember and rt._config_path is not None:
        try:
            remember_model_selection(rt._config_path, entry.id, resolved)
        except SnowError as err:
            default_error = err
        else:
            default_saved = True
            rt._default_model_id = entry.id

    rt._refresh_usage_snapshot()
    rt._info = replace(rt._info, entry=entry, thinking=resolved)
    rt._emit_sync(ModelChanged(rt.session_id, entry, resolved))
    rt._emit_state()
    return ModelSwitchResult(
        changed=True,
        entry=entry,
        thinking=resolved,
        default_saved=default_saved,
        default_error=default_error,
        sync_error=sync_error,
    )


def prepare_switch_to_new(
    rt: Any, *, workspace: Path | None = None, tools: Any = None
) -> tuple[Any, bool, str | None, Any]:
    """Validate and assemble a fresh session before releasing old locks or resources."""
    action = "switch projects" if workspace is not None else "switch sessions"
    rt.check_switch_allowed(action)

    new_tools = tools
    created_tools = False
    if new_tools is None and workspace is not None:
        if rt._tools_factory is not None:
            new_tools = rt._tools_factory(
                Path(workspace), rt._config_path, rt.capabilities.interactive
            )
        else:
            new_tools = build_root_tools(
                Path(workspace),
                model_config_path=rt._config_path,
                interactive=rt.capabilities.interactive,
            )
        created_tools = True

    target_tools = rt._tools if new_tools is None else new_tools
    next_session_id = new_session_id() if rt._persistence is not None else None
    prev_mode = rt.mode
    try:
        if new_tools is None:
            rt._set_tools_mode(AUTO)
        new_session = call_session_factory(
            rt._session_factory,
            rt._entry,
            target_tools,
            primer=rt._fresh_primer(target_tools),
            thinking=rt._thinking,
            initial_history=(),
            session_id=next_session_id,
            system_prompt=DEFAULT_SYSTEM_PROMPT,
            chat_rules=rt.capabilities.chat_rules,
        )
    except BaseException:
        if new_tools is None:
            rt._set_tools_mode(prev_mode)
        if created_tools and new_tools is not None:
            close_fn = getattr(new_tools, "close", None)
            if callable(close_fn):
                close_fn()
        raise
    return new_tools, created_tools, next_session_id, new_session


def finalize_switch_to_new(
    rt: Any,
    *,
    workspace: Path | None,
    new_tools: Any,
    created_tools: bool,
    next_session_id: str | None,
    new_session: Any,
    kind: Literal["new", "project"] | None,
) -> SessionInfo:
    """Tear down old session resources and adopt the prepared new session."""
    prev_session_id = rt.session_id
    prev_persisted = bool(getattr(rt._persistence, "persisted", False))
    had_goal = rt._goal is not None
    old_tools = rt._tools
    old_owns_tools = rt._owns_tools

    rt._generation += 1
    rt._unbind_interaction(cancel=True)
    rt._unsubscribe_background()
    rt._clear_goal_internal()
    if new_tools is None:
        rt._terminate_all_background(reset=True)
    else:
        rt._terminate_all_background(reset=False)
        if old_owns_tools and old_tools is not None:
            close_fn = getattr(old_tools, "close", None)
            if callable(close_fn):
                close_fn()
    if rt._persistence is not None:
        new_root = getattr(new_tools, "root", workspace) if new_tools is not None else None
        rt._persistence.switch_to_new(
            session_id=next_session_id,
            workspace=Path(new_root) if new_root is not None else None,
        )
    if new_tools is not None:
        rt._tools = new_tools
        rt._owns_tools = created_tools
    rt._session = new_session
    rt._bind_session_inbox()
    rt._subscribe_background()
    rt._bind_interaction()
    rt._reset_session_ephemeral_state()
    rt._info = make_session_info(
        session=rt._session,
        persistence=rt._persistence,
        cwd=rt.cwd,
        entry=rt._entry,
        thinking=rt._thinking,
        resumed=False,
    )
    if not rt._closed:
        rt._phase = "idle"

    if had_goal:
        rt._emit_sync(
            RuntimeNote(rt.session_id, "goal cleared with session switch.", level="note")
        )
    switch_kind: Literal["new", "project"] = (
        kind if kind is not None else ("project" if workspace is not None else "new")
    )
    rt._emit_sync(
        SessionSwitched(
            session_id=rt.session_id,
            info=rt._info,
            previous_session_id=prev_session_id,
            previous_persisted=prev_persisted,
            kind=switch_kind,
        )
    )
    rt._emit_state()
    return rt._info


def prepare_switch_to_resumed(
    rt: Any, target_session_id: str, *, config: ModelsConfig | None = None
) -> Any:
    """Validate and lock the target session before touching the active session."""
    rt.check_switch_allowed("switch sessions")
    if rt._persistence is None:
        raise SnowError("session_unavailable", "Saved sessions are not available here.")
    models_cfg = config if config is not None else ModelsConfig(
        entries=rt._entries,
        default_id=rt._default_model_id,
        config_path=rt._config_path or Path("models.yaml"),
    )
    return rt._persistence.resume_in_place(
        target_session_id,
        config=models_cfg,
        current_workspace=rt.cwd,
    )


def finalize_switch_to_resumed(rt: Any, opened: Any) -> SessionInfo:
    """Tear down old session resources and adopt the resumed session."""
    prev_session_id = rt._info.session_id
    prev_persisted = rt._info.persisted
    had_goal = rt._goal is not None

    rt._generation += 1
    rt._unbind_interaction(cancel=True)
    rt._unsubscribe_background()
    rt._clear_goal_internal()
    rt._terminate_all_background(reset=True)
    pending = rt.pending_request
    target_mode = (
        PLAN
        if (pending is not None and pending.mode == PLAN and rt.capabilities.plan_mode)
        else AUTO
    )
    rt._set_tools_mode(target_mode)
    thinking = (
        opened.thinking
        if pending is not None
        else resolved_thinking(opened.entry, opened.thinking)
    )
    rt._session = call_session_factory(
        rt._session_factory,
        opened.entry,
        rt._tools,
        primer=rt._fresh_primer(rt._tools),
        thinking=thinking,
        initial_history=tuple(opened.messages),
        session_id=rt.session_id,
        system_prompt=DEFAULT_SYSTEM_PROMPT,
        chat_rules=rt.capabilities.chat_rules,
    )
    rt._bind_session_inbox()
    rt._subscribe_background()
    rt._bind_interaction()
    rt._entry = opened.entry
    rt._thinking = thinking
    rt._reset_session_ephemeral_state()
    rt._info = make_session_info(
        session=rt._session,
        persistence=rt._persistence,
        cwd=rt.cwd,
        entry=opened.entry,
        thinking=thinking,
        resumed=True,
        turns=opened.turns,
        total_turns=opened.total_turns,
        model_fallback_from=opened.model_fallback_from,
        notes=opened.notes,
    )
    if not rt._closed:
        rt._phase = "idle"

    if had_goal:
        rt._emit_sync(
            RuntimeNote(rt.session_id, "goal cleared with session switch.", level="note")
        )
    rt._emit_sync(
        SessionSwitched(
            session_id=rt.session_id,
            info=rt._info,
            previous_session_id=prev_session_id,
            previous_persisted=prev_persisted,
            kind="resume",
        )
    )
    rt._emit_state()
    return rt._info


async def switch_to_new(
    rt: Any,
    *,
    workspace: Path | None = None,
    tools: Any = None,
    kind: Literal["new", "project"] | None = None,
) -> SessionInfo:
    new_tools, created, next_id, new_session = prepare_switch_to_new(
        rt, workspace=workspace, tools=tools
    )
    if rt.has_running_subagents:
        rt._phase = "switching"
        try:
            await rt._close_subagents()
        except BaseException:
            if not rt._closed:
                rt._phase = "idle"
            raise
    return finalize_switch_to_new(
        rt,
        workspace=workspace,
        new_tools=new_tools,
        created_tools=created,
        next_session_id=next_id,
        new_session=new_session,
        kind=kind,
    )


def request_switch_to_new(
    rt: Any,
    *,
    workspace: Path | None = None,
    tools: Any = None,
    kind: Literal["new", "project"] | None = None,
    on_done: Callable[[SessionInfo], None] | None = None,
) -> SessionInfo | None:
    new_tools, created, next_id, new_session = prepare_switch_to_new(
        rt, workspace=workspace, tools=tools
    )
    if not rt.has_running_subagents:
        info = finalize_switch_to_new(
            rt,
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
    _defer_switch_after_subagents(
        rt,
        lambda: finalize_switch_to_new(
            rt,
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


async def switch_to_resumed(
    rt: Any, target_session_id: str, *, config: ModelsConfig | None = None
) -> SessionInfo:
    opened = prepare_switch_to_resumed(rt, target_session_id, config=config)
    if rt.has_running_subagents:
        rt._phase = "switching"
        try:
            await rt._close_subagents()
        except BaseException:
            if not rt._closed:
                rt._phase = "idle"
            raise
    return finalize_switch_to_resumed(rt, opened)


def request_switch_to_resumed(
    rt: Any,
    target_session_id: str,
    *,
    config: ModelsConfig | None = None,
    on_done: Callable[[SessionInfo], None] | None = None,
) -> SessionInfo | None:
    opened = prepare_switch_to_resumed(rt, target_session_id, config=config)
    if not rt.has_running_subagents:
        info = finalize_switch_to_resumed(rt, opened)
        if on_done is not None:
            on_done(info)
        return info
    _defer_switch_after_subagents(
        rt, lambda: finalize_switch_to_resumed(rt, opened), on_done=on_done
    )
    return None


def _defer_switch_after_subagents(
    rt: Any,
    finalize: Callable[[], SessionInfo],
    *,
    on_done: Callable[[SessionInfo], None] | None = None,
    cleanup_on_abort: Callable[[], None] | None = None,
) -> None:
    run_id = rt._begin_run("switching")
    gen = rt._generation

    async def _finish() -> None:
        try:
            await rt._close_subagents()
        finally:
            if rt._active_run == run_id and gen == rt._generation:
                rt._active_run = None
                rt._active_task = None
                rt._stopping = False
        if rt._closed or rt._closing or gen != rt._generation:
            if cleanup_on_abort is not None:
                cleanup_on_abort()
            return
        info = finalize()
        if on_done is not None:
            on_done(info)

    rt._launch_task(_finish())


__all__ = [
    "finalize_switch_to_new",
    "finalize_switch_to_resumed",
    "prepare_switch_to_new",
    "prepare_switch_to_resumed",
    "request_switch_to_new",
    "request_switch_to_resumed",
    "switch_model",
    "switch_to_new",
    "switch_to_resumed",
]
