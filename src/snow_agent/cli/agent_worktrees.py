"""Handlers of the ``snow-agent agent worktree`` commands and run footer helper."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ..core import services
from .parser import ParsedInvocation
from .render import emit_json, success_envelope


def render_worktree_footer(worktree: dict[str, Any]) -> None:
    """Render a concise text footer for ``agent run --worktree`` (and ``--goal``)."""
    state_parts: list[str] = ["dirty" if worktree.get("dirty") else "clean"]
    ahead = int(worktree.get("ahead_commits") or 0)
    if ahead:
        state_parts.append(f"+{ahead} commit(s)")
    print(
        f"worktree: {worktree['name']} ({worktree['branch']}, {', '.join(state_parts)})"
    )
    print(f"  path: {worktree['path']}")
    if worktree.get("dirty_origin"):
        print("  note: origin workspace has uncommitted changes that were not copied")
    print(f"  next: snow agent worktree remove {worktree['name']}")


def _status_summary(item: dict[str, Any]) -> str:
    parts: list[str] = []
    if not item.get("exists"):
        parts.append("[missing]")
    else:
        parts.append("dirty" if item.get("dirty") else "clean")
        ahead = int(item.get("ahead_commits") or 0)
        if ahead:
            parts.append(f"+{ahead} commit(s)")
    active_ids = item.get("active_session_ids") or []
    if active_ids:
        parts.append(f"[active: {', '.join(active_ids)}]")
    if item.get("owner_kind") == "subagent":
        parts.append("(subagent)")
    return "  ".join(parts)


def _cmd_agent_worktree_list(parsed: ParsedInvocation) -> int:
    result = services.agent_worktree_list(cwd=parsed.options.get("--cwd"))
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    worktrees = result["worktrees"]
    if not worktrees:
        print(f"No managed worktrees found for {result['repo_root']}.")
        print("  next: snow-agent agent chat --worktree NAME")
        print("  next: snow-agent agent run --worktree NAME 'PROMPT'")
        return 0
    print(f"Managed worktrees ({result['count']}) for {result['repo_root']}:")
    for item in worktrees:
        branch = item.get("current_branch") or item.get("branch") or "(detached)"
        base_short = str(item.get("base_commit") or "")[:12]
        status = _status_summary(item)
        print(f"  {item['name']}  branch: {branch}  base: {base_short}  {status}")
        print(f"    path: {item['path']}")
    return 0


def _cmd_agent_worktree_remove(parsed: ParsedInvocation) -> int:
    result = services.agent_worktree_remove(
        str(parsed.arguments["NAME"]),
        cwd=parsed.options.get("--cwd"),
        force=bool(parsed.options.get("--force")),
        delete_branch=bool(parsed.options.get("--delete-branch")),
    )
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    print(f"Removed worktree '{result['name']}' ({result['path']}).")
    if result.get("branch_deleted"):
        print(f"  branch deleted: {result['branch']}")
    else:
        print(f"  branch kept: {result['branch']}")
    return 0


def _cmd_agent_worktree_prune(parsed: ParsedInvocation) -> int:
    result = services.agent_worktree_prune(cwd=parsed.options.get("--cwd"))
    if parsed.options.get("--json"):
        emit_json(success_envelope(result))
        return 0
    pruned = result["pruned"]
    if not pruned:
        print("No stale worktree metadata found.")
        return 0
    print(f"Pruned {result['count']} stale worktree record(s):")
    for name in pruned:
        print(f"  {name}")
    return 0


HANDLERS: dict[tuple[str, ...], Callable[[ParsedInvocation], int]] = {
    ("agent", "worktree", "list"): _cmd_agent_worktree_list,
    ("agent", "worktree", "remove"): _cmd_agent_worktree_remove,
    ("agent", "worktree", "prune"): _cmd_agent_worktree_prune,
}
