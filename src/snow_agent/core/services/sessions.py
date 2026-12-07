"""Saved built-in agent session services: offline listing, reading and deletion."""

from __future__ import annotations

from typing import Any


def agent_sessions_list(
    *, cwd: str | None = None, limit: Any = 20, cursor: str | None = None
) -> dict[str, Any]:
    """One page of saved built-in agent sessions (offline, read-only)."""
    from ..agent_sessions import agent_sessions_list as _impl

    return _impl(cwd=cwd, limit=limit, cursor=cursor)


def agent_sessions_show(
    session_id: str, *, include_messages: bool = False, limit: Any = None
) -> dict[str, Any]:
    """One session's stored turns (and optionally its neutral messages)."""
    from ..agent_sessions import agent_sessions_show as _impl

    return _impl(session_id, include_messages=include_messages, limit=limit)


def agent_sessions_delete(session_id: str) -> dict[str, Any]:
    """Delete one saved built-in agent session under its exclusive lock."""
    from ..agent_sessions import agent_sessions_delete as _impl

    return _impl(session_id)
