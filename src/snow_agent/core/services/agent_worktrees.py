"""Managed git worktree services and startup resolution helpers for the built-in agent."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from ..errors import SnowError


def validate_worktree_options(
    *,
    worktree: str | None,
    worktree_base: str | None,
    session_id: str | None,
) -> None:
    """Validate startup ``--worktree`` / ``--worktree-base`` flag combinations."""
    if worktree is None and worktree_base is not None:
        raise SnowError(
            "invalid_arguments",
            "--worktree-base requires --worktree.",
            next_steps=(
                "Pass --worktree NAME together with --worktree-base REF,"
                " or omit --worktree-base.",
            ),
        )
    if worktree is not None and session_id is not None:
        raise SnowError(
            "invalid_arguments",
            "Cannot combine --worktree with --session.",
            next_steps=(
                "Resume the saved session directly with --session ID"
                " (its bound workspace applies), or use --worktree NAME [--continue].",
            ),
        )


def resolve_startup_worktree(
    *,
    cwd: str | Path | None,
    worktree: str | None,
    worktree_base: str | None,
    session_id: str | None,
    continue_latest: bool,
    config_dir: Path | str | None = None,
) -> tuple[str | Path | None, Any]:
    """Validate and resolve startup ``--worktree`` flags before opening ``AgentRuntime``.

    Returns ``(effective_cwd, ensured)`` where ``ensured`` is ``None`` when
    ``--worktree`` was not requested (leaving ``cwd`` untouched).
    """
    validate_worktree_options(
        worktree=worktree,
        worktree_base=worktree_base,
        session_id=session_id,
    )
    if worktree is None:
        return cwd, None
    from ..agent_worktree import ensure_worktree

    origin_cwd = Path(cwd) if cwd is not None else Path(os.getcwd())
    ensured = ensure_worktree(
        origin_cwd,
        worktree,
        base_ref=worktree_base,
        config_dir=config_dir,
        owner_kind="session",
        must_exist=continue_latest,
    )
    return ensured.effective_cwd, ensured


def summarize_active_worktree(
    worktree: Any,
    *,
    ensured: Any = None,
    config_dir: Path | str | None = None,
) -> dict[str, Any] | None:
    """Inspect the active worktree and return the structured CLI/JSON summary."""
    if worktree is None:
        return None
    from ..agent_worktree import WorktreeMeta, find_worktree_by_path, inspect_worktree

    meta = (
        ensured.meta
        if ensured is not None
        else find_worktree_by_path(worktree.worktree_path, config_dir=config_dir)
    )
    if meta is None:
        meta = WorktreeMeta(
            name=worktree.name,
            worktree_path=worktree.worktree_path,
            branch=worktree.branch,
            base_ref=worktree.base_ref,
            base_commit=worktree.base_commit,
            origin_repo_root=worktree.origin_repo_root,
            origin_cwd=worktree.origin_cwd,
            relative_subpath="",
            common_dir=worktree.common_dir,
            owner_kind="session",
            owner_id=None,
            created_at="",
        )
    status = inspect_worktree(meta, config_dir=config_dir)
    summary: dict[str, Any] = {
        "name": status.meta.name,
        "path": str(status.meta.worktree_path),
        "branch": status.current_branch or status.meta.branch,
        "origin_repo_root": str(status.meta.origin_repo_root),
        "base_commit": status.meta.base_commit,
        "dirty": status.dirty,
        "ahead_commits": status.ahead_commits,
    }
    if ensured is not None:
        summary["dirty_origin"] = bool(ensured.dirty_origin)
    return summary


def agent_worktree_list(*, cwd: str | None = None) -> dict[str, Any]:
    """List Snow-managed git worktrees for the repository containing ``cwd``."""
    from ..agent_worktree import detect_git_repo, list_worktrees

    origin = cwd or os.getcwd()
    repo = detect_git_repo(origin)
    statuses = list_worktrees(origin)
    items = [status.to_public_dict() for status in statuses]
    return {
        "repo_root": str(repo.repo_root),
        "count": len(items),
        "worktrees": items,
    }


def agent_worktree_remove(
    name: str,
    *,
    cwd: str | None = None,
    force: bool = False,
    delete_branch: bool = False,
) -> dict[str, Any]:
    """Safely remove one Snow-managed git worktree."""
    from ..agent_worktree import remove_worktree

    return remove_worktree(
        cwd or os.getcwd(),
        name,
        force=force,
        delete_branch=delete_branch,
    )


def agent_worktree_prune(*, cwd: str | None = None) -> dict[str, Any]:
    """Prune stale git worktree records and orphaned Snow metadata."""
    from ..agent_worktree import prune_worktrees

    return prune_worktrees(cwd or os.getcwd())
