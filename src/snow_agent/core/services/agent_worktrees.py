"""Managed git worktree services and startup resolution helpers for the built-in agent."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..errors import SnowError

if TYPE_CHECKING:
    from ..agent_worktree import EnsuredWorktree, WorktreeContext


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
) -> tuple[str | Path | None, EnsuredWorktree | None]:
    """Return the effective workspace and optional isolation context."""
    validate_worktree_options(worktree=worktree, worktree_base=worktree_base, session_id=session_id)
    if worktree is None:
        return cwd, None
    from ..agent_worktree import ensure_worktree

    ensured = ensure_worktree(
        cwd if cwd is not None else Path.cwd(),
        worktree,
        base_ref=worktree_base,
        config_dir=config_dir,
        must_exist=continue_latest,
    )
    return ensured.effective_cwd, ensured


def summarize_active_worktree(
    worktree: WorktreeContext | None,
    *,
    ensured: EnsuredWorktree | None = None,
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
        meta = WorktreeMeta.from_context(worktree)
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

    repo = detect_git_repo(cwd or os.getcwd())
    items = [status.to_public_dict() for status in list_worktrees(repo)]
    return {"repo_root": str(repo.repo_root), "count": len(items), "worktrees": items}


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
