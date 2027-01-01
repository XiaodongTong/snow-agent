"""Managed git worktree lifecycle, session metadata and write boundaries."""

from __future__ import annotations

import contextlib
import re
import secrets
import shutil
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import platform_fs as fs
from .agent_plan import InvalidParams, _only_keys, _text
from .agent_session_store import DB_FILENAME, is_session_locked, now_iso
from .agent_worktree_git import (
    GIT_TIMEOUT_S,
    RepoIdentity,
    ahead_commit_count,
    branch_tip,
    compute_repo_key,
    current_branch,
    detect_git_repo,
    git,
    git_status_paths,
    git_worktrees,
    resolve_commit,
    valid_ref_argument,
    validate_branch_name,
)
from .agent_worktree_include import MAX_INCLUDE_FILE_BYTES as MAX_INCLUDE_FILE_BYTES
from .agent_worktree_include import MAX_INCLUDE_FILES as MAX_INCLUDE_FILES
from .agent_worktree_include import MAX_INCLUDE_RULES_BYTES as MAX_INCLUDE_RULES_BYTES
from .agent_worktree_include import MAX_INCLUDE_SCAN_ENTRIES as MAX_INCLUDE_SCAN_ENTRIES
from .agent_worktree_include import MAX_INCLUDE_TOTAL_BYTES as MAX_INCLUDE_TOTAL_BYTES
from .agent_worktree_include import WORKTREE_INCLUDE_FILENAME as WORKTREE_INCLUDE_FILENAME
from .agent_worktree_include import copy_worktree_includes as _copy_includes_impl
from .agent_worktree_metadata import (
    META_DIRNAME,
    WORKTREE_ENV_VARS,
    WORKTREES_DIRNAME,
    EnsuredWorktree,
    WorktreeContext,
    WorktreeMeta,
    WorktreeStatus,
    bind_worktree_owner,
    find_worktree_by_path,
    is_managed_worktree_path,
    metadata_dir,
    metadata_entries,
    read_meta,
    target_paths,
    worktrees_root_dir,
)
from .agent_worktree_metadata import (
    write_meta_atomic as _write_meta_atomic,
)
from .config import resolve_config_dir
from .errors import SnowError
from .logutil import log_event

WORKTREE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_REPO_LOCKS_GUARD = threading.Lock()
_REPO_LOCKS: dict[str, threading.Lock] = {}


def _repo_lock(common_dir: Path) -> threading.Lock:
    """Serialize mutating git worktree/branch ops on the same repository within this process."""
    key = fs.path_key(common_dir)
    with _REPO_LOCKS_GUARD:
        lock = _REPO_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _REPO_LOCKS[key] = lock
        return lock
SESSION_BRANCH_PREFIX = "snow/wt/"
SUBAGENT_BRANCH_PREFIX = "snow/sub/"
MAX_REPORTED_CHANGED_FILES = 50

ENTER_WORKTREE_TOOL = "EnterWorktree"
MAX_ENTER_WORKTREE_REASON_CHARS = 200
MAX_ENTER_WORKTREE_BASE_REF_CHARS = 256

ENTER_WORKTREE_SCHEMA: dict[str, Any] = {
    "type": "function",
    "name": ENTER_WORKTREE_TOOL,
    "description": (
        "Request user approval to create or attach an isolated git worktree"
        " and switch this session into it. Only call when the user explicitly"
        " asks for a worktree or isolated branch."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "minLength": 1,
                "maxLength": 64,
                "description": (
                    "Optional worktree slug (letters, digits, '.', '_', '-');"
                    " omit to generate a short name."
                ),
            },
            "reason": {
                "type": "string",
                "minLength": 1,
                "maxLength": MAX_ENTER_WORKTREE_REASON_CHARS,
                "description": "Short reason shown to the user for entering the worktree.",
            },
            "base_ref": {
                "type": "string",
                "minLength": 1,
                "maxLength": MAX_ENTER_WORKTREE_BASE_REF_CHARS,
                "description": "Optional base git ref (defaults to HEAD).",
            },
        },
        "required": ["reason"],
        "additionalProperties": False,
    },
}


@dataclass(frozen=True)
class EnterWorktreeArgs:
    """Validated arguments for the ``EnterWorktree`` tool."""

    name: str | None
    reason: str
    base_ref: str | None


def validate_worktree_name(name: str) -> str:
    """Validate a worktree slug; raise ``invalid_arguments`` when invalid."""
    if not isinstance(name, str) or not WORKTREE_NAME_RE.fullmatch(name) or ".." in name:
        raise SnowError(
            "invalid_arguments",
            f"Invalid worktree name {name!r}: must match {WORKTREE_NAME_RE.pattern}"
            " and must not contain '..', '/', '\\\\', or be '.meta'.",
            next_steps=("Use a short alphanumeric slug such as 'feat-auth' or 'fix_123'.",),
        )
    return name


def generate_worktree_name(*, prefix: str = "wt") -> str:
    """Generate a short readable worktree slug such as ``wt-a1b2c3``."""
    return validate_worktree_name(f"{prefix}-{secrets.token_hex(3)}")


def default_worktree_branch(
    name: str, *, owner_kind: str = "session", role_id: str | None = None
) -> str:
    """Default git branch name for a managed worktree."""
    if owner_kind == "subagent":
        return f"{SUBAGENT_BRANCH_PREFIX}{f'{role_id}-{name}' if role_id else name}"
    return f"{SESSION_BRANCH_PREFIX}{name}"


def _resolve_effective_cwd(worktree_path: Path, relative_subpath: str) -> tuple[Path, bool]:
    root = worktree_path.resolve()
    candidate = root / relative_subpath
    if candidate.is_dir() and not fs.is_symlink_or_junction(candidate):
        resolved = candidate.resolve()
        if resolved.is_relative_to(root):
            return resolved, False
    return root, True


def _copy_worktree_includes(
    origin_repo_root: Path, worktree_path: Path
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    return _copy_includes_impl(
        origin_repo_root,
        worktree_path,
        max_rules_bytes=MAX_INCLUDE_RULES_BYTES,
        max_file_bytes=MAX_INCLUDE_FILE_BYTES,
        max_files=MAX_INCLUDE_FILES,
        max_total_bytes=MAX_INCLUDE_TOTAL_BYTES,
        max_scan_entries=MAX_INCLUDE_SCAN_ENTRIES,
        git_timeout=GIT_TIMEOUT_S,
    )


def _active_session_ids_for_worktree(meta: WorktreeMeta, config_dir: Path) -> tuple[str, ...]:
    active: set[str] = set()
    wt_root = meta.worktree_path.resolve() if meta.worktree_path.exists() else meta.worktree_path
    db_path = config_dir / DB_FILENAME
    owner = meta.owner_id if meta.owner_kind == "session" else None
    if db_path.is_file():
        with contextlib.suppress(sqlite3.Error):
            db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
            with contextlib.closing(db):
                rows = db.execute("SELECT session_id, cwd FROM sessions").fetchall()
            for sid, cwd in rows:
                if not isinstance(sid, str) or not isinstance(cwd, str):
                    continue
                # Persisted cwd takes precedence over metadata after a session exits.
                if sid == owner:
                    owner = None
                path = Path(cwd)
                if (path.resolve() if path.exists() else path).is_relative_to(wt_root):
                    active.add(sid)
    if owner:
        active.add(owner)  # Turn zero may hold a lock without a row yet.
    locked = []
    for sid in sorted(active):
        with contextlib.suppress(SnowError):
            if is_session_locked(sid, base_dir=config_dir):
                locked.append(sid)
    return tuple(locked)


def _resolve_target_state(
    repo: RepoIdentity,
    slug: str,
    wt_path: Path,
    meta_file: Path,
    target_branch: str,
    *,
    explicit_branch: bool,
    base_ref: str | None,
    must_exist: bool,
) -> WorktreeMeta | None:
    git_wts = git_worktrees(repo.repo_root)
    existing = read_meta(meta_file)
    wt_res = wt_path.resolve()
    if existing is not None:
        existing.check_target(slug, wt_path)
    if (
        existing is not None
        and wt_path.is_dir()
        and wt_res in git_wts
        and existing.common_dir.resolve() == repo.common_dir
    ):
        actual_branch = git_wts[wt_res]
        if explicit_branch and existing.branch != target_branch:
            raise SnowError(
                "worktree_conflict", f"Worktree {slug!r} already uses branch {existing.branch!r}."
            )
        if actual_branch != existing.branch:
            actual = f"branch {actual_branch!r}" if actual_branch is not None else "detached HEAD"
            raise SnowError(
                "worktree_conflict",
                f"Worktree {slug!r} is on {actual}, expected {existing.branch!r}.",
            )
        if base_ref is not None:
            req = resolve_commit(repo.repo_root, base_ref)
            ref_diff = base_ref != existing.base_ref and existing.base_ref != "HEAD"
            if req != existing.base_commit or ref_diff:
                raise SnowError(
                    "worktree_conflict",
                    f"Worktree {slug!r} base {existing.base_ref!r} ({existing.base_commit[:12]})"
                    f" conflicts with requested {base_ref!r} ({req[:12]}).",
                    next_steps=("Omit --worktree-base to attach, or choose a new name.",),
                )
        return existing
    if must_exist:
        raise SnowError(
            "worktree_not_found",
            f"Managed worktree {slug!r} does not exist for repository {repo.repo_root}.",
            next_steps=("Run 'snow agent worktree list' or omit --continue to create one.",),
            details={"name": slug, "origin_repo_root": str(repo.repo_root)},
        )
    if wt_path.exists():
        raise SnowError(
            "worktree_conflict",
            f"Path {wt_path} already exists and is not a valid managed worktree for this repo.",
            next_steps=("Choose another name or run 'snow agent worktree prune'.",),
        )
    in_use = next((p for p, branch in git_wts.items() if branch == target_branch), None)
    if in_use is not None:
        raise SnowError(
            "worktree_branch_in_use",
            f"Branch {target_branch!r} is already checked out in worktree {in_use}.",
            details={"branch": target_branch, "checked_out_at": str(in_use)},
        )
    if branch_tip(repo.repo_root, target_branch) is not None:
        raise SnowError(
            "worktree_branch_exists",
            f"Branch {target_branch!r} already exists in {repo.repo_root}; refusing to reuse it.",
            details={"branch": target_branch},
        )
    return None


def ensure_worktree(
    origin_cwd: Path | str,
    name: str,
    *,
    base_ref: str | None = None,
    branch: str | None = None,
    config_dir: Path | str | None = None,
    owner_kind: str = "session",
    owner_id: str | None = None,
    must_exist: bool = False,
) -> EnsuredWorktree:
    """Create or attach a managed git worktree for ``origin_cwd``."""
    slug = validate_worktree_name(name)
    if owner_kind not in ("session", "subagent"):
        raise SnowError("invalid_arguments", f"Unsupported worktree owner_kind {owner_kind!r}.")
    repo = detect_git_repo(origin_cwd)
    cfg = resolve_config_dir(config_dir)
    wt_path, meta_file = target_paths(cfg, repo.repo_key, slug)

    target_branch = validate_branch_name(
        repo.repo_root, branch or default_worktree_branch(slug, owner_kind=owner_kind)
    )
    with _repo_lock(repo.common_dir):
        dirty_origin = bool(git_status_paths(repo.repo_root))
        existing = _resolve_target_state(
            repo, slug, wt_path, meta_file, target_branch,
            explicit_branch=branch is not None, base_ref=base_ref, must_exist=must_exist,
        )
        if existing is not None:
            meta = (
                bind_worktree_owner(existing, owner_id, config_dir=cfg)
                if (owner_id and not existing.owner_id)
                else existing
            )
            eff_cwd, fallback = _resolve_effective_cwd(wt_path, repo.relative_subpath)
            return EnsuredWorktree(
                meta.to_context(managed=True), meta, eff_cwd, False, dirty_origin, fallback
            )

        eff_base = base_ref if base_ref is not None else "HEAD"
        base_commit = resolve_commit(repo.repo_root, eff_base)
        wt_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        meta_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        target_paths(cfg, repo.repo_key, slug)

        git(repo.repo_root, "worktree", "add", "-b", target_branch, str(wt_path), base_commit)
        try:
            resolved_wt = wt_path.resolve()
            meta = WorktreeMeta(
                slug, resolved_wt, target_branch, eff_base, base_commit, repo.repo_root,
                repo.origin_cwd, repo.relative_subpath, repo.common_dir,
                owner_kind, owner_id, now_iso(),
            )
            _write_meta_atomic(meta_file, meta)
            copied, skipped = _copy_worktree_includes(repo.repo_root, resolved_wt)
            eff_cwd, fallback = _resolve_effective_cwd(resolved_wt, repo.relative_subpath)
        except BaseException:
            _rollback_created_worktree(repo.repo_root, wt_path, target_branch, meta_file)
            raise
    log_event(
        "agent_worktree_created", name=slug, owner_kind=owner_kind,
        dirty_origin=dirty_origin, copied_includes=len(copied),
    )
    return EnsuredWorktree(
        meta.to_context(managed=True), meta, eff_cwd, True, dirty_origin, fallback, copied, skipped,
    )


def _rollback_created_worktree(
    repo_root: Path, wt_path: Path, branch: str, meta_file: Path
) -> None:
    with contextlib.suppress(SnowError, OSError):
        git(repo_root, "worktree", "remove", "--force", str(wt_path), check=False)
    if wt_path.exists() and not fs.is_symlink_or_junction(wt_path):
        with contextlib.suppress(OSError):
            shutil.rmtree(wt_path)
    with contextlib.suppress(SnowError, OSError):
        git(repo_root, "worktree", "prune", check=False)
    with contextlib.suppress(SnowError, OSError):
        git(repo_root, "branch", "-D", branch, check=False)
    with contextlib.suppress(OSError):
        meta_file.unlink(missing_ok=True)


def inspect_worktree(meta: WorktreeMeta, *, config_dir: Path | str | None = None) -> WorktreeStatus:
    """Inspect a managed worktree's filesystem, git and session-lock state."""
    cfg = resolve_config_dir(config_dir)
    exists = meta.worktree_path.is_dir() and not fs.is_symlink_or_junction(meta.worktree_path)
    if exists:
        paths = git_status_paths(meta.worktree_path)
        dirty, changed = bool(paths), tuple(paths[:MAX_REPORTED_CHANGED_FILES])
        ahead = ahead_commit_count(meta.worktree_path, meta.base_commit)
        branch = current_branch(meta.worktree_path)
    else:
        dirty, changed, ahead, branch = False, (), 0, None
    return WorktreeStatus(
        meta, exists, dirty, ahead, branch, _active_session_ids_for_worktree(meta, cfg), changed
    )


def list_worktrees(
    origin_cwd: Path | str | RepoIdentity, *, config_dir: Path | str | None = None
) -> tuple[WorktreeStatus, ...]:
    """List all Snow-managed worktrees belonging to the repository."""
    repo = origin_cwd if isinstance(origin_cwd, RepoIdentity) else detect_git_repo(origin_cwd)
    cfg = resolve_config_dir(config_dir)
    directory = metadata_dir(cfg, repo.repo_key)
    return tuple(
        inspect_worktree(meta, config_dir=cfg)
        for _, meta in metadata_entries(directory, repo) if meta is not None
    )


def remove_worktree(
    origin_cwd: Path | str,
    name: str,
    *,
    force: bool = False,
    delete_branch: bool = False,
    config_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Safely remove a managed worktree, protecting active sessions and unsaved changes."""
    slug = validate_worktree_name(name)
    repo, cfg = detect_git_repo(origin_cwd), resolve_config_dir(config_dir)
    wt_path, meta_file = target_paths(cfg, repo.repo_key, slug)
    meta = read_meta(meta_file)
    if meta is None or meta.common_dir.resolve() != repo.common_dir:
        raise SnowError(
            "worktree_not_found",
            f"Managed worktree {slug!r} was not found for repository {repo.repo_root}.",
            next_steps=("Run 'snow agent worktree list' to see managed worktrees.",),
            details={"name": slug},
        )
    meta.check_target(slug, wt_path)
    st = inspect_worktree(meta, config_dir=cfg)
    if st.active_session_ids:
        raise SnowError(
            "worktree_in_use",
            f"Worktree {slug!r} is held by active session(s): {', '.join(st.active_session_ids)}.",
            next_steps=("Close or switch the active session(s) before removing this worktree.",),
            details={
                "name": slug,
                "path": str(meta.worktree_path),
                "active_session_ids": list(st.active_session_ids),
            },
        )
    if not force and st.exists and (st.dirty or st.ahead_commits > 0):
        parts: list[str] = []
        if st.dirty:
            preview = ", ".join(st.changed_files[:5])
            extra = f" (+{len(st.changed_files) - 5} more)" if len(st.changed_files) > 5 else ""
            parts.append(f"uncommitted changes ({preview}{extra})")
        if st.ahead_commits > 0:
            parts.append(f"{st.ahead_commits} commit(s) ahead of {meta.base_commit[:12]}")
        raise SnowError(
            "worktree_has_changes",
            f"Refusing to remove worktree {slug!r}: it has {' and '.join(parts)}.",
            next_steps=("Inspect or merge your changes, or pass --force to discard them.",),
            details={
                "name": slug,
                "path": str(meta.worktree_path),
                "branch": meta.branch,
                "dirty": st.dirty,
                "ahead_commits": st.ahead_commits,
                "changed_files": list(st.changed_files),
            },
        )
    with _repo_lock(repo.common_dir):
        if st.exists and meta.worktree_path.resolve() in git_worktrees(repo.repo_root):
            flags = ("--force",) if force else ()
            git(repo.repo_root, "worktree", "remove", *flags, str(meta.worktree_path))
        else:
            if st.exists:
                shutil.rmtree(meta.worktree_path)
            git(repo.repo_root, "worktree", "prune", check=False)

        tip = branch_tip(repo.repo_root, meta.branch) if delete_branch else None
        branch_deleted = tip is not None
        if branch_deleted:
            flag = "-D" if force or tip == meta.base_commit else "-d"
            git(repo.repo_root, "branch", flag, meta.branch)

        meta_file.unlink(missing_ok=True)
    log_event("agent_worktree_removed", name=slug, force=force, branch_deleted=branch_deleted)
    return {
        "removed": True, "name": slug, "path": str(meta.worktree_path),
        "branch": meta.branch, "branch_deleted": branch_deleted,
    }


def prune_worktrees(
    origin_cwd: Path | str, *, config_dir: Path | str | None = None
) -> dict[str, Any]:
    """Prune stale git worktree records and orphaned Snow metadata files."""
    repo, cfg = detect_git_repo(origin_cwd), resolve_config_dir(config_dir)
    meta_dir = metadata_dir(cfg, repo.repo_key)
    with _repo_lock(repo.common_dir):
        git(repo.repo_root, "worktree", "prune")
        registered = git_worktrees(repo.repo_root)
        pruned: list[str] = []
        for entry, meta in metadata_entries(meta_dir, repo):
            if meta is not None:
                path = meta.worktree_path
                live = (
                    path.is_dir() and not fs.is_symlink_or_junction(path)
                    and path.resolve() in registered
                )
                if live or _active_session_ids_for_worktree(meta, cfg):
                    continue
            entry.unlink(missing_ok=True)
            pruned.append(meta.name if meta else entry.stem)
    log_event("agent_worktree_pruned", count=len(pruned))
    return {"pruned": pruned, "count": len(pruned)}


def _blocked_write_message(worktree: WorktreeContext, target: Path) -> str:
    return (
        f"Active session is isolated in worktree {worktree.name!r} ({worktree.worktree_path});"
        f" writes to origin/other worktree ({target}) are blocked."
        " Use a relative path inside the active worktree."
    )


def check_worktree_write_boundary(
    target: Path, worktree: WorktreeContext | None
) -> tuple[str, str] | None:
    """Block writes targeting ``origin_repo_root`` or any sibling worktree of the same repo."""
    if worktree is None:
        return None
    resolved, active_root = target.resolve(), worktree.worktree_path.resolve()
    if resolved.is_relative_to(active_root):
        return None
    origin_root, common_dir = worktree.origin_repo_root.resolve(), worktree.common_dir.resolve()
    if resolved.is_relative_to(origin_root) or resolved.is_relative_to(common_dir):
        return ("worktree_origin_write_blocked", _blocked_write_message(worktree, resolved))
    probe = active_root if active_root.is_dir() else (
        origin_root if origin_root.is_dir() else common_dir
    )
    if probe.is_dir():
        for root in git_worktrees(probe):
            if resolved.is_relative_to(root):
                return ("worktree_origin_write_blocked", _blocked_write_message(worktree, resolved))
    return None


def worktree_unset_env() -> dict[str, None]:
    """Override map clearing all ``SNOW_WORKTREE_*`` variables for Bash subprocesses."""
    return dict.fromkeys(WORKTREE_ENV_VARS)


def format_worktree_primer(worktree: WorktreeContext) -> str:
    """Structured primer block appended right after ``Workspace: <cwd>``."""
    return "\n".join(
        (
            "Worktree (isolated):",
            f"- Name: {worktree.name}",
            f"- Branch: {worktree.branch}",
            f"- Worktree root: {worktree.worktree_path}",
            f"- Origin workspace: {worktree.origin_repo_root}",
            "- Rule: Edit files inside this worktree; do not edit the origin checkout.",
        )
    )


def parse_enter_worktree(params: object) -> EnterWorktreeArgs:
    """Validate ``EnterWorktree`` tool arguments; raise :class:`InvalidParams` on error."""
    if not isinstance(params, dict):
        raise InvalidParams("Tool parameters must be a JSON object.")
    _only_keys(params, frozenset({"name", "reason", "base_ref"}), ENTER_WORKTREE_TOOL)
    reason = _text(
        params.get("reason"), "reason", ENTER_WORKTREE_TOOL, MAX_ENTER_WORKTREE_REASON_CHARS
    )
    name = None
    if params.get("name") is not None:
        if not isinstance(params["name"], str):
            raise InvalidParams(f"{ENTER_WORKTREE_TOOL}: 'name' must be a string.")
        try:
            name = validate_worktree_name(params["name"])
        except SnowError as err:
            raise InvalidParams(err.message) from err
    base_ref = None
    if params.get("base_ref") is not None:
        base_ref = _text(
            params["base_ref"], "base_ref", ENTER_WORKTREE_TOOL, MAX_ENTER_WORKTREE_BASE_REF_CHARS
        )
        if not valid_ref_argument(base_ref):
            raise InvalidParams(f"EnterWorktree: invalid 'base_ref' {params['base_ref']!r}.")
    return EnterWorktreeArgs(name, reason, base_ref)


def preview_enter_worktree(
    origin_cwd: Path | str,
    *,
    name: str | None = None,
    base_ref: str | None = None,
    config_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Read-only preview of an ``EnterWorktree`` request before showing a confirmation card."""
    repo, cfg = detect_git_repo(origin_cwd), resolve_config_dir(config_dir)
    slug = validate_worktree_name(name) if name is not None else generate_worktree_name()
    wt_path, meta_file = target_paths(cfg, repo.repo_key, slug)
    branch = validate_branch_name(repo.repo_root, default_worktree_branch(slug))
    eff_base = base_ref if base_ref is not None else "HEAD"
    base_commit = resolve_commit(repo.repo_root, eff_base)
    existing = _resolve_target_state(
        repo, slug, wt_path, meta_file, branch,
        explicit_branch=False, base_ref=base_ref, must_exist=False,
    )
    return {
        "name": slug,
        "branch": branch,
        "worktree_path": str(wt_path),
        "base_ref": eff_base,
        "base_commit": base_commit,
        "base_short": base_commit[:12],
        "origin_repo_root": str(repo.repo_root),
        "origin_cwd": str(repo.origin_cwd),
        "dirty_origin": bool(git_status_paths(repo.repo_root)),
        "attaching": existing is not None,
    }


def enter_worktree_result(answer: dict[str, Any] | None) -> dict[str, Any]:
    """Encode the host's response to an ``EnterWorktree`` request as a tool envelope."""
    if answer is None:
        note = "The user cancelled the worktree request. Stay in the current workspace."
        return {"ok": True, "data": {"approved": False, "status": "cancelled", "note": note}}
    if not answer.get("approved"):
        err = answer.get("error")
        if err:
            raw_code = err.get("code") if isinstance(err, dict) else answer.get("error_code")
            raw_msg = err.get("message") if isinstance(err, dict) else err
            code = str(raw_code or "worktree_enter_failed")
            msg = str(raw_msg or "Entering the worktree failed.")
            return {"ok": False, "error": {"code": code, "message": msg}}
        status = str(answer.get("status") or "rejected")
        note = (
            "The user declined to enter a worktree. Stay in the current workspace"
            " before making edits."
        )
        return {"ok": True, "data": {"approved": False, "status": status, "note": note}}
    worktree = dict(answer.get("worktree") or {})
    note = (
        "The user approved entering the isolated worktree and this session has switched to it."
        " The next request will include the updated workspace primer and project instructions."
    )
    if worktree.get("dirty_origin"):
        note += (
            " Uncommitted changes in the origin workspace were left untouched and were not copied."
        )
    return {
        "ok": True,
        "data": {"approved": True, "status": "entered", "worktree": worktree, "note": note},
    }


__all__ = [
    "ENTER_WORKTREE_SCHEMA", "ENTER_WORKTREE_TOOL",
    "MAX_ENTER_WORKTREE_BASE_REF_CHARS", "MAX_ENTER_WORKTREE_REASON_CHARS",
    "MAX_INCLUDE_FILES", "MAX_INCLUDE_FILE_BYTES", "MAX_INCLUDE_RULES_BYTES",
    "MAX_INCLUDE_SCAN_ENTRIES", "MAX_INCLUDE_TOTAL_BYTES", "MAX_REPORTED_CHANGED_FILES",
    "META_DIRNAME", "SESSION_BRANCH_PREFIX", "SUBAGENT_BRANCH_PREFIX",
    "WORKTREES_DIRNAME", "WORKTREE_ENV_VARS", "WORKTREE_INCLUDE_FILENAME", "WORKTREE_NAME_RE",
    "EnsuredWorktree", "EnterWorktreeArgs", "RepoIdentity",
    "WorktreeContext", "WorktreeMeta", "WorktreeStatus",
    "bind_worktree_owner", "check_worktree_write_boundary", "compute_repo_key",
    "default_worktree_branch", "detect_git_repo", "ensure_worktree", "enter_worktree_result",
    "find_worktree_by_path", "format_worktree_primer", "generate_worktree_name",
    "inspect_worktree", "is_managed_worktree_path", "list_worktrees",
    "parse_enter_worktree", "preview_enter_worktree", "prune_worktrees",
    "remove_worktree", "validate_branch_name", "validate_worktree_name",
    "worktree_unset_env", "worktrees_root_dir",
]
