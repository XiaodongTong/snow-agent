"""Construction seams for main chat sessions and isolated goal reviewers."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Any

from ...core.agent_goal_verify import REVIEWER_PRIMER
from ...core.agent_models import ModelEntry, ThinkingChoice, default_thinking


def call_factory(
    factory: Callable[..., Any],
    entry: Any,
    tools: Any,
    thinking: Any,
    initial_history: tuple[Any, ...] = (),
    session_id: str | None = None,
) -> Any:
    """Invoke the injected session factory, passing accepted keyword args.

    Legacy factories keep their ``(entry, tools, thinking)`` shape; persisted
    history and the stable session id (OpenCode) pass only when accepted.
    """
    try:
        params = inspect.signature(factory).parameters
    except (TypeError, ValueError):
        params = {}
    kwargs: dict[str, Any] = {}
    if initial_history and "initial_history" in params:
        kwargs["initial_history"] = initial_history
    if session_id and "session_id" in params:
        kwargs["session_id"] = session_id
    if not kwargs:
        return factory(entry, tools, thinking)
    return factory(entry, tools, thinking, **kwargs)


def persistence_session_id(persistence: Any) -> str | None:
    """The persisted session id, or ``None`` without persistence."""
    return getattr(persistence, "session_id", None)


def resolved_thinking(
    entry: ModelEntry, thinking: ThinkingChoice | None
) -> ThinkingChoice | None:
    """A model with intensities always runs on one of them.

    Only a model without reasoning options sends no thinking parameters;
    there is no "provider default" the user could land on.
    """
    return default_thinking(entry) if thinking is None else thinking


def default_reviewer_session(entry: Any, tools: Any) -> Any:
    """The real isolated reviewer session; tests inject their own factory."""
    from ...core.agent_loop import AgentSession

    return AgentSession(
        entry,
        tools,
        primer=REVIEWER_PRIMER,
        assess_goal=False,
    )
