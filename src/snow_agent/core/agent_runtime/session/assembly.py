"""Shared root-session, toolset and reviewer assembly for :mod:`agent_runtime`."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...agent_capability_tools import AgentTools
from ...agent_goal_verify import REVIEWER_PRIMER, ReadOnlyAgentTools
from ...agent_models import (
    ModelEntry,
    ModelsConfig,
    ThinkingChoice,
    default_thinking,
    load_models_config,
    read_api_key,
    select_model,
    select_reasoning,
)
from ...agent_prompt import DEFAULT_SYSTEM_PROMPT
from ...agent_rules import chat_rules as load_chat_rules
from ...agent_sessions import open_or_resume_session
from ...agent_worktree import WorktreeContext
from ...errors import SnowError
from ..state import RuntimeSpec, SessionInfo


def resolved_thinking(
    entry: ModelEntry, thinking: ThinkingChoice | None
) -> ThinkingChoice | None:
    """A model with intensities always runs on one of them."""
    return default_thinking(entry) if thinking is None else thinking


def resolve_session_factory(factory: Callable[..., Any] | None) -> Callable[..., Any]:
    """Resolve the effective root-session factory at call time."""
    return factory or build_root_session


def build_root_tools(
    workspace: Path,
    *,
    config_dir: Path | None = None,
    model_config_path: Path | None = None,
    interactive: bool = False,
    worktree: WorktreeContext | None = None,
) -> AgentTools:
    """Construct the composite toolset for a root session after verifying workspace."""
    root = Path(workspace).resolve()
    if not root.is_dir():
        raise SnowError(
            "invalid_workspace",
            f"Workspace root {root} is not an existing directory.",
            next_steps=("Point the agent at an existing workspace directory.",),
        )
    return AgentTools(
        root,
        config_dir=config_dir,
        model_config_path=model_config_path,
        interactive=interactive,
        worktree=worktree,
    )


def build_root_session(
    entry: ModelEntry,
    tools: Any,
    *,
    limits: Any | None = None,
    primer: str | None = None,
    thinking: ThinkingChoice | None = None,
    initial_history: tuple[Any, ...] = (),
    session_id: str | None = None,
    system_prompt: str | None = None,
    chat_rules: bool = False,
) -> Any:
    """Construct the real root :class:`AgentSession` with explicit host differences."""
    from ...agent_loop import AgentSession

    effective_primer = primer
    if effective_primer is None:
        primer_fn = getattr(tools, "primer", None)
        if callable(primer_fn):
            effective_primer = primer_fn()
    rule_loader = None
    if chat_rules:
        root = getattr(tools, "root", None)
        if root is not None:
            rule_loader = lambda: load_chat_rules(root)  # noqa: E731
    return AgentSession(
        entry,
        tools,
        limits=limits,
        thinking=thinking,
        primer=effective_primer,
        rule_loader=rule_loader,
        initial_history=initial_history,
        session_id=session_id,
        system_prompt=DEFAULT_SYSTEM_PROMPT if system_prompt is None else system_prompt,
    )


def call_session_factory(
    factory: Callable[..., Any],
    entry: Any,
    tools: Any,
    *,
    limits: Any | None = None,
    primer: str | None = None,
    thinking: Any | None = None,
    initial_history: tuple[Any, ...] = (),
    session_id: str | None = None,
    system_prompt: str | None = None,
    chat_rules: bool = False,
) -> Any:
    """Invoke a root-session factory, forwarding only the keyword args it accepts."""
    try:
        params = inspect.signature(factory).parameters
    except (TypeError, ValueError):
        return factory(entry, tools, limits, primer)
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params.values())
    all_kwargs: dict[str, Any] = {
        "limits": limits,
        "primer": primer,
        "thinking": thinking,
        "initial_history": initial_history,
        "session_id": session_id,
        "system_prompt": system_prompt,
    }
    if "chat_rules" in params:
        all_kwargs["chat_rules"] = chat_rules
    if has_var_kw:
        return factory(entry, tools, **all_kwargs)
    kwargs = {name: value for name, value in all_kwargs.items() if name in params}
    if kwargs:
        return factory(entry, tools, **kwargs)
    if has_var_pos:
        return factory(entry, tools, thinking)
    return factory(entry, tools, limits, primer)


def build_reviewer_session(
    entry: ModelEntry,
    root: Path,
    *,
    factory: Callable[..., Any] | None = None,
) -> tuple[Any, str]:
    """Build an isolated read-only reviewer session and read its API key."""
    tools = ReadOnlyAgentTools(root)
    if factory is not None:
        try:
            params = inspect.signature(factory).parameters
        except (TypeError, ValueError):
            params = {}
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if has_var_kw or "primer" in params:
            session = factory(entry, tools, primer=REVIEWER_PRIMER)
        else:
            session = factory(entry, tools)
    else:
        from ...agent_loop import AgentSession

        session = AgentSession(entry, tools, primer=REVIEWER_PRIMER)
    return session, read_api_key(entry)


@dataclass
class AssembledSession:
    """Live root-session objects assembled for one :class:`AgentRuntime`."""

    entry: ModelEntry
    thinking: ThinkingChoice | None
    tools: Any
    session: Any
    persistence: Any
    info: SessionInfo
    entries: tuple[ModelEntry, ...]
    config_path: Path | None
    default_model_id: str | None
    owns_tools: bool
    owns_persistence: bool


def make_session_info(
    *,
    session: Any,
    persistence: Any,
    cwd: Path,
    entry: ModelEntry,
    thinking: ThinkingChoice | None,
    resumed: bool = False,
    turns: tuple[Any, ...] = (),
    total_turns: int | None = None,
    model_fallback_from: str | None = None,
    notes: tuple[str, ...] = (),
    worktree: WorktreeContext | None = None,
) -> SessionInfo:
    """Build immutable session metadata from the current runtime state."""
    persisted = bool(getattr(persistence, "persisted", False)) if persistence is not None else False
    turn_count = (
        int(getattr(persistence, "turn_count", 0)) if persistence is not None else 0
    )
    sid = getattr(persistence, "session_id", None) if persistence is not None else None
    orphaned = tuple(getattr(session, "orphaned_background", ()) or ())
    return SessionInfo(
        session_id=sid,
        cwd=cwd,
        entry=entry,
        thinking=thinking,
        persisted=persisted,
        resumed=resumed,
        turn_count=turn_count,
        turns=tuple(turns),
        title=getattr(persistence, "title", ""),
        unfinished=getattr(persistence, "unfinished", None),
        total_turns=turn_count if total_turns is None else int(total_turns),
        model_fallback_from=model_fallback_from,
        notes=tuple(notes),
        orphaned_background=orphaned,
        worktree=worktree,
    )


def fresh_primer(tools: Any) -> str | None:
    primer_fn = getattr(tools, "primer", None)
    return primer_fn() if callable(primer_fn) else None


def open_runtime_session(spec: RuntimeSpec) -> AssembledSession:
    """Open or resume one root session, cleaning up partial resources on any error."""
    persistence = spec.persistence
    owns_persistence = False
    owns_tools = False
    tools: Any = spec.tools

    config: ModelsConfig | None = spec.config
    entries = tuple(spec.entries)
    config_path = Path(spec.config_path) if spec.config_path is not None else None
    default_model_id = spec.default_model_id
    initial_history = tuple(spec.initial_history)
    initial_turns = tuple(spec.initial_turns)
    total_turns = int(spec.total_turns)
    startup_notes = tuple(spec.startup_notes)
    model_fallback_from: str | None = None
    resumed = False
    active_worktree: WorktreeContext | None = spec.worktree

    if persistence is None and spec.use_persistence and spec.entry is None:
        if config is None:
            config = load_models_config(spec.config_path)
        entries = tuple(config.entries)
        config_path = config.config_path
        default_model_id = config.default_id
        mode = "chat" if spec.capabilities.interactive else "run"
        opened = open_or_resume_session(
            config=config,
            model_id=spec.model_id,
            cwd=str(spec.cwd) if spec.cwd is not None else None,
            session_id=spec.session_id,
            continue_latest=spec.continue_latest,
            reasoning=spec.reasoning,
            mode=mode,
            store=spec.store,
            worktree=spec.worktree,
        )
        persistence = opened.controller
        owns_persistence = True
        entry = opened.entry
        thinking = opened.thinking
        cwd = Path(opened.cwd).resolve()
        initial_history = opened.messages
        initial_turns = opened.turns
        total_turns = opened.total_turns
        startup_notes = opened.notes
        model_fallback_from = opened.model_fallback_from
        resumed = opened.resumed
        active_worktree = opened.worktree
    else:
        if config is not None:
            if not entries:
                entries = tuple(config.entries)
            if config_path is None:
                config_path = config.config_path
            if default_model_id is None:
                default_model_id = config.default_id
        entry = spec.entry
        if entry is None:
            if config is None:
                config = load_models_config(spec.config_path)
                entries = tuple(config.entries)
                config_path = config.config_path
                default_model_id = config.default_id
            entry = select_model(config, spec.model_id)
        if spec.reasoning is not None:
            thinking = select_reasoning(entry, spec.reasoning)
        else:
            thinking = spec.thinking
        if spec.cwd is not None:
            cwd = Path(spec.cwd).resolve()
        elif tools is not None and getattr(tools, "root", None) is not None:
            cwd = Path(tools.root).resolve()
        elif persistence is not None and getattr(persistence, "cwd", None):
            cwd = Path(persistence.cwd).resolve()
        else:
            cwd = Path.cwd().resolve()
        if active_worktree is None and persistence is not None:
            persisted_wt = getattr(persistence, "worktree", None)
            if isinstance(persisted_wt, WorktreeContext):
                active_worktree = persisted_wt
        if active_worktree is None and tools is not None:
            tool_wt = getattr(tools, "worktree", None)
            if isinstance(tool_wt, WorktreeContext):
                active_worktree = tool_wt
        resumed = (
            bool(getattr(persistence, "persisted", False))
            if persistence is not None
            else False
        )
        model_fallback_from = (
            getattr(persistence, "model_fallback_from", None) if persistence is not None else None
        )

    pending = getattr(persistence, "pending", None) if persistence is not None else None
    if pending is None and spec.capabilities.interactive:
        thinking = resolved_thinking(entry, thinking)

    try:
        if tools is None:
            if spec.tools_factory is not None:
                try:
                    params = inspect.signature(spec.tools_factory).parameters
                except (TypeError, ValueError):
                    params = {}
                if "worktree" in params or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                ):
                    tools = spec.tools_factory(
                        cwd, config_path, spec.capabilities.interactive, worktree=active_worktree
                    )
                else:
                    tools = spec.tools_factory(cwd, config_path, spec.capabilities.interactive)
            else:
                store_obj = getattr(persistence, "store", None) if persistence is not None else None
                store_dir = getattr(store_obj, "base_dir", None) if store_obj is not None else None
                tools = build_root_tools(
                    cwd,
                    config_dir=store_dir if isinstance(store_dir, Path) else None,
                    model_config_path=config_path,
                    interactive=spec.capabilities.interactive,
                    worktree=active_worktree,
                )
            owns_tools = True
        else:
            tool_root = getattr(tools, "root", None)
            if isinstance(tool_root, Path):
                cwd = tool_root.resolve()
            if active_worktree is None:
                tool_wt = getattr(tools, "worktree", None)
                if isinstance(tool_wt, WorktreeContext):
                    active_worktree = tool_wt

        factory = resolve_session_factory(spec.session_factory)
        session_id = getattr(persistence, "session_id", None) if persistence is not None else None
        session = call_session_factory(
            factory,
            entry,
            tools,
            primer=fresh_primer(tools),
            thinking=thinking,
            initial_history=initial_history,
            session_id=session_id,
            system_prompt=DEFAULT_SYSTEM_PROMPT,
            chat_rules=spec.capabilities.chat_rules,
        )
        checkpoint = getattr(persistence, "checkpoint", None) if persistence is not None else None
        if checkpoint is not None:
            session.checkpoint = checkpoint
    except BaseException:
        if owns_tools and tools is not None:
            close_tools = getattr(tools, "close", None)
            if callable(close_tools):
                close_tools()
        if owns_persistence and persistence is not None:
            persistence.close()
        raise

    info = make_session_info(
        session=session,
        persistence=persistence,
        cwd=cwd,
        entry=entry,
        thinking=thinking,
        resumed=resumed,
        turns=initial_turns,
        total_turns=total_turns,
        model_fallback_from=model_fallback_from,
        notes=startup_notes,
        worktree=active_worktree,
    )
    return AssembledSession(
        entry=entry,
        thinking=thinking,
        tools=tools,
        session=session,
        persistence=persistence,
        info=info,
        entries=entries,
        config_path=config_path,
        default_model_id=default_model_id,
        owns_tools=owns_tools,
        owns_persistence=owns_persistence,
    )


__all__ = [
    "AssembledSession",
    "build_reviewer_session",
    "build_root_session",
    "build_root_tools",
    "call_session_factory",
    "fresh_primer",
    "make_session_info",
    "open_runtime_session",
    "resolve_session_factory",
    "resolved_thinking",
]
