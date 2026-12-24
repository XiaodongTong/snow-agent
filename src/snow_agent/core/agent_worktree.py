"""Git worktree isolation management and write-boundary guards for the built-in agent.

Managed worktrees live outside the repository tree under
``<config_dir>/worktrees/<repo-key>/<name>`` with metadata beside them in
``<config_dir>/worktrees/<repo-key>/.meta/<name>.json``. Keeping worktrees out
of the checkout avoids ``.git`` path segments (which suppress file discovery),
keeps origin ``git status`` clean, and avoids nested-repo scans.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .agent_plan import InvalidParams
from .agent_session_store import DB_FILENAME, is_session_locked
from .agent_worktree_include import MAX_INCLUDE_FILE_BYTES as MAX_INCLUDE_FILE_BYTES
from .agent_worktree_include import MAX_INCLUDE_FILES as MAX_INCLUDE_FILES
from .agent_worktree_include import MAX_INCLUDE_RULES_BYTES as MAX_INCLUDE_RULES_BYTES
from .agent_worktree_include import MAX_INCLUDE_SCAN_ENTRIES as MAX_INCLUDE_SCAN_ENTRIES
from .agent_worktree_include import MAX_INCLUDE_TOTAL_BYTES as MAX_INCLUDE_TOTAL_BYTES
from .agent_worktree_include import WORKTREE_INCLUDE_FILENAME as WORKTREE_INCLUDE_FILENAME
from .agent_worktree_include import copy_worktree_includes as _copy_includes_impl
from .config import resolve_config_dir
from .errors import SnowError
from .logutil import log_event

WORKTREES_DIRNAME = "worktrees"
META_DIRNAME = ".meta"
WORKTREE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_REPO_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

SESSION_BRANCH_PREFIX = "snow/wt/"
SUBAGENT_BRANCH_PREFIX = "snow/sub/"
WORKTREE_ENV_VARS: tuple[str, ...] = (
    "SNOW_WORKTREE_NAME",
    "SNOW_WORKTREE_PATH",
    "SNOW_WORKTREE_BRANCH",
    "SNOW_WORKTREE_ORIGIN",
)

MAX_REPORTED_CHANGED_FILES = 50
_GIT_TIMEOUT_S = 60.0

#: Model tool contract for requesting worktree isolation (exposed in Stage 3).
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


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _is_same_or_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _git(
    cwd: Path, *args: str, check: bool = True, text: bool = True
) -> subprocess.CompletedProcess[Any]:
    """Run one git command with explicit argv (never a shell)."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=text,
            timeout=_GIT_TIMEOUT_S,
        )
    except FileNotFoundError as err:
        raise SnowError(
            "git_missing",
            "The git executable was not found on this machine.",
            next_steps=("Install git or make it available on PATH.",),
        ) from err
    except subprocess.TimeoutExpired as err:
        raise SnowError(
            "git_timeout",
            f"git {' '.join(args)} timed out.",
            next_steps=("Check the repository state and retry.",),
        ) from err
    if check and proc.returncode != 0:
        raw = proc.stderr
        stderr = raw if isinstance(raw, str) else raw.decode("utf-8", "replace")
        raise SnowError(
            "git_failed",
            f"git {' '.join(args)} failed with exit code {proc.returncode}.",
            next_steps=("Check the repository state and retry.",),
            details={"stderr": stderr.strip()[-2000:]},
        )
    return proc


def _req_strs(data: Mapping[str, Any], keys: tuple[str, ...], label: str) -> None:
    if not isinstance(data, Mapping):
        raise ValueError(f"{label} must be a mapping.")
    for key in keys:
        if not isinstance(data.get(key), str) or not data[key]:
            raise ValueError(f"{label} field {key!r} must be a non-empty string.")


# ---- data models ----------------------------------------------------------------


@dataclass(frozen=True)
class RepoIdentity:
    """Normalized git repository identity for a working directory."""

    repo_root: Path
    common_dir: Path
    repo_key: str
    origin_cwd: Path
    relative_subpath: str


_CTX_STR_KEYS = (
    "name", "worktree_path", "branch", "base_ref", "base_commit",
    "origin_repo_root", "origin_cwd", "common_dir",
)
_META_STR_KEYS = (*_CTX_STR_KEYS, "owner_kind", "created_at")


@dataclass(frozen=True)
class WorktreeContext:
    """Immutable runtime context of an active isolated worktree."""

    name: str
    worktree_path: Path
    branch: str
    base_ref: str
    base_commit: str
    origin_repo_root: Path
    origin_cwd: Path
    common_dir: Path
    managed: bool = True

    def env_vars(self) -> dict[str, str]:
        """Environment variables exposed to Bash subprocesses while isolated."""
        return {
            "SNOW_WORKTREE_NAME": self.name,
            "SNOW_WORKTREE_PATH": str(self.worktree_path),
            "SNOW_WORKTREE_BRANCH": self.branch,
            "SNOW_WORKTREE_ORIGIN": str(self.origin_repo_root),
        }

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-friendly dictionary for persistence and events."""
        return {
            "name": self.name,
            "worktree_path": str(self.worktree_path),
            "branch": self.branch,
            "base_ref": self.base_ref,
            "base_commit": self.base_commit,
            "origin_repo_root": str(self.origin_repo_root),
            "origin_cwd": str(self.origin_cwd),
            "common_dir": str(self.common_dir),
            "managed": bool(self.managed),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WorktreeContext:
        """Reconstruct a :class:`WorktreeContext` from a persisted dictionary."""
        _req_strs(data, _CTX_STR_KEYS, "Worktree context")
        managed = data.get("managed", True)
        if not isinstance(managed, bool):
            raise ValueError("Worktree context field 'managed' must be a boolean.")
        return cls(
            name=data["name"],
            worktree_path=Path(data["worktree_path"]),
            branch=data["branch"],
            base_ref=data["base_ref"],
            base_commit=data["base_commit"],
            origin_repo_root=Path(data["origin_repo_root"]),
            origin_cwd=Path(data["origin_cwd"]),
            common_dir=Path(data["common_dir"]),
            managed=managed,
        )


@dataclass(frozen=True)
class WorktreeMeta:
    """On-disk metadata at ``<config_dir>/worktrees/<repo-key>/.meta/<name>.json``."""

    name: str
    worktree_path: Path
    branch: str
    base_ref: str
    base_commit: str
    origin_repo_root: Path
    origin_cwd: Path
    relative_subpath: str
    common_dir: Path
    owner_kind: str
    owner_id: str | None
    created_at: str

    def to_context(self, *, managed: bool = True) -> WorktreeContext:
        return WorktreeContext(
            self.name, self.worktree_path, self.branch, self.base_ref, self.base_commit,
            self.origin_repo_root, self.origin_cwd, self.common_dir, managed=managed,
        )

    def to_dict(self) -> dict[str, Any]:
        doc = self.to_context().to_dict()
        doc.pop("managed", None)
        doc.update(
            relative_subpath=self.relative_subpath,
            owner_kind=self.owner_kind,
            owner_id=self.owner_id,
            created_at=self.created_at,
        )
        return doc

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WorktreeMeta:
        _req_strs(data, _META_STR_KEYS, "Worktree metadata")
        rel, owner_id = data.get("relative_subpath", ""), data.get("owner_id")
        if not isinstance(rel, str):
            raise ValueError("Worktree metadata field 'relative_subpath' must be a string.")
        if owner_id is not None and not isinstance(owner_id, str):
            raise ValueError("Worktree metadata field 'owner_id' must be a string or null.")
        ctx = WorktreeContext.from_dict({**data, "managed": True})
        return cls(
            ctx.name, ctx.worktree_path, ctx.branch, ctx.base_ref, ctx.base_commit,
            ctx.origin_repo_root, ctx.origin_cwd, rel, ctx.common_dir,
            data["owner_kind"], owner_id, data["created_at"],
        )


@dataclass(frozen=True)
class EnsuredWorktree:
    """Result of creating or attaching to a managed worktree."""

    context: WorktreeContext
    meta: WorktreeMeta
    effective_cwd: Path
    created: bool
    dirty_origin: bool
    subpath_fallback: bool
    copied_includes: tuple[str, ...] = ()
    skipped_includes: tuple[str, ...] = ()


@dataclass(frozen=True)
class WorktreeStatus:
    """Live inspection snapshot of one managed worktree."""

    meta: WorktreeMeta
    exists: bool
    dirty: bool
    ahead_commits: int
    current_branch: str | None
    active_session_ids: tuple[str, ...]
    changed_files: tuple[str, ...] = ()

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "name": self.meta.name,
            "path": str(self.meta.worktree_path),
            "branch": self.meta.branch,
            "current_branch": self.current_branch,
            "base_ref": self.meta.base_ref,
            "base_commit": self.meta.base_commit,
            "origin_repo_root": str(self.meta.origin_repo_root),
            "origin_cwd": str(self.meta.origin_cwd),
            "owner_kind": self.meta.owner_kind,
            "owner_id": self.meta.owner_id,
            "created_at": self.meta.created_at,
            "exists": self.exists,
            "dirty": self.dirty,
            "ahead_commits": self.ahead_commits,
            "active": bool(self.active_session_ids),
            "active_session_ids": list(self.active_session_ids),
            "changed_files": list(self.changed_files),
        }


@dataclass(frozen=True)
class _GitWorktreeEntry:
    path: Path
    branch: str | None


@dataclass(frozen=True)
class EnterWorktreeArgs:
    """Validated arguments for the ``EnterWorktree`` tool."""

    name: str | None
    reason: str
    base_ref: str | None


# ---- naming, repo detection & path safety ---------------------------------------


def validate_worktree_name(name: str) -> str:
    """Validate a worktree slug; raise ``invalid_arguments`` when invalid."""
    if (
        not isinstance(name, str)
        or not WORKTREE_NAME_RE.fullmatch(name)
        or ".." in name
        or "/" in name
        or "\\" in name
        or name.lower() == META_DIRNAME
    ):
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


def validate_branch_name(repo_root: Path, branch: str) -> str:
    """Validate a branch name via ``git check-ref-format --branch``."""
    if (
        not isinstance(branch, str)
        or not branch
        or branch.startswith("-")
        or _CONTROL_RE.search(branch)
    ):
        raise SnowError("invalid_arguments", f"Invalid worktree branch name {branch!r}.")
    if _git(repo_root, "check-ref-format", "--branch", branch, check=False).returncode != 0:
        raise SnowError(
            "invalid_arguments",
            f"Branch name {branch!r} is not a valid git branch reference.",
            next_steps=("Use a simpler worktree name containing letters, digits, '-' or '_'.",),
        )
    return branch


def compute_repo_key(common_dir: Path) -> str:
    """Compute ``<repo-basename>-<sha256(real_common_dir)[:12]>``."""
    real_common = common_dir.resolve()
    raw = (
        real_common.parent.name
        if real_common.name == ".git"
        else real_common.name.removesuffix(".git")
    )
    slug = _REPO_SLUG_RE.sub("-", raw).strip(".-")[:48] or "repo"
    return f"{slug}-{hashlib.sha256(str(real_common).encode('utf-8')).hexdigest()[:12]}"


def detect_git_repo(cwd: Path | str) -> RepoIdentity:
    """Detect the git repository enclosing ``cwd`` or raise ``worktree_not_git``."""
    target = Path(cwd)
    if not target.is_dir():
        raise SnowError(
            "worktree_not_git",
            f"Directory {target} does not exist or is not inside a git repository.",
            next_steps=("Run inside an existing git repository checkout.",),
        )
    origin_cwd = target.resolve()
    top = _git(origin_cwd, "rev-parse", "--show-toplevel", check=False)
    if top.returncode != 0 or not top.stdout.strip():
        raise SnowError(
            "worktree_not_git",
            f"Directory {origin_cwd} is not inside a git repository.",
            next_steps=("Initialize or switch to a git repository before using worktrees.",),
        )
    common = _git(
        origin_cwd, "rev-parse", "--path-format=absolute", "--git-common-dir", check=False
    )
    if common.returncode != 0 or not common.stdout.strip():
        raise SnowError("worktree_not_git", f"Could not determine git common dir for {origin_cwd}.")
    repo_root = Path(top.stdout.strip()).resolve()
    raw_common = Path(common.stdout.strip())
    common_dir = (
        raw_common.resolve() if raw_common.is_absolute() else (origin_cwd / raw_common).resolve()
    )
    try:
        rel = origin_cwd.relative_to(repo_root).as_posix()
        subpath = "" if rel == "." else rel
    except ValueError:
        subpath = ""
    return RepoIdentity(repo_root, common_dir, compute_repo_key(common_dir), origin_cwd, subpath)


def worktrees_root_dir(config_dir: Path | str | None = None) -> Path:
    """Return ``<config_dir>/worktrees``."""
    return resolve_config_dir(config_dir) / WORKTREES_DIRNAME


def _assert_no_symlink(path: Path, label: str) -> None:
    if path.is_symlink():
        raise SnowError(
            "worktree_invalid_path",
            f"Refusing to use symbolic link for worktree {label}: {path}.",
            next_steps=(f"Remove the symbolic link at {path} and use a real directory.",),
            details={"path": str(path), "label": label},
        )


def _check_bucket_paths(
    config_dir: Path, repo_key: str, name: str | None = None
) -> tuple[Path, Path, Path, Path | None, Path | None]:
    wt_root = config_dir / WORKTREES_DIRNAME
    bucket, meta_dir = wt_root / repo_key, wt_root / repo_key / META_DIRNAME
    _assert_no_symlink(wt_root, "root directory")
    _assert_no_symlink(bucket, "repository bucket")
    _assert_no_symlink(meta_dir, "metadata directory")
    if name is None:
        return wt_root, bucket, meta_dir, None, None
    wt_path, meta_file = bucket / name, meta_dir / f"{name}.json"
    _assert_no_symlink(wt_path, "target path")
    _assert_no_symlink(meta_file, "metadata file")
    if ".git" in wt_path.parts:
        raise SnowError(
            "worktree_invalid_path", f"Worktree path must not contain '.git': {wt_path}."
        )
    return wt_root, bucket, meta_dir, wt_path, meta_file


def is_managed_worktree_path(path: Path | str, *, config_dir: Path | str | None = None) -> bool:
    """Whether ``path`` lies under ``<config_dir>/worktrees``."""
    wt_root = worktrees_root_dir(config_dir)
    try:
        r_root, r_path = wt_root.resolve(), Path(path).resolve()
    except OSError:
        return False
    return r_path != r_root and _is_same_or_within(r_path, r_root)


def find_worktree_by_path(
    path: Path | str, *, config_dir: Path | str | None = None
) -> WorktreeMeta | None:
    """Return the :class:`WorktreeMeta` owning ``path`` if it is inside a managed worktree."""
    wt_root = worktrees_root_dir(config_dir)
    if wt_root.is_symlink() or not wt_root.is_dir():
        return None
    try:
        rel = Path(path).resolve().relative_to(wt_root.resolve())
    except (OSError, ValueError):
        return None
    if len(rel.parts) < 2 or rel.parts[1] == META_DIRNAME:
        return None
    meta_file = wt_root / rel.parts[0] / META_DIRNAME / f"{rel.parts[1]}.json"
    return _read_meta(meta_file) if (not meta_file.is_symlink() and meta_file.is_file()) else None


# ---- git inspection & metadata helpers ------------------------------------------


def _list_git_worktrees(repo_or_dir: Path) -> list[_GitWorktreeEntry]:
    proc = _git(repo_or_dir, "worktree", "list", "--porcelain", "-z", check=False, text=False)
    if proc.returncode != 0:
        return []
    entries: list[_GitWorktreeEntry] = []
    cur: dict[str, Any] = {}
    for token in proc.stdout.split(b"\0"):
        line = token.decode("utf-8", errors="surrogateescape")
        if not line:
            if "path" in cur:
                raw = Path(cur["path"])
                resolved = raw.resolve() if raw.exists() else raw
                entries.append(_GitWorktreeEntry(resolved, cur.get("branch")))
            cur = {}
            continue
        key, _, val = line.partition(" ")
        if key == "worktree":
            cur["path"] = val
        elif key == "branch":
            cur["branch"] = val.removeprefix("refs/heads/")
    return entries


def _resolve_commit(repo_root: Path, ref: str) -> str:
    if not isinstance(ref, str) or not ref or ref.startswith("-") or _CONTROL_RE.search(ref):
        raise SnowError("invalid_arguments", f"Invalid git base ref {ref!r}.")
    proc = _git(repo_root, "rev-parse", "--verify", f"{ref}^{{commit}}", check=False)
    commit = proc.stdout.strip()
    if proc.returncode != 0 or len(commit) < 7:
        raise SnowError(
            "invalid_arguments",
            f"Base ref {ref!r} could not be resolved to a commit in {repo_root}.",
            next_steps=("Verify the ref exists and the repository has at least one commit.",),
            details={"base_ref": ref},
        )
    return commit


def _branch_exists(repo_root: Path, branch: str) -> bool:
    proc = _git(repo_root, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False)
    return proc.returncode == 0


def _branch_tip(repo_root: Path, branch: str) -> str | None:
    proc = _git(repo_root, "rev-parse", "--verify", f"refs/heads/{branch}", check=False)
    return proc.stdout.strip() or None if proc.returncode == 0 else None


def _git_status_paths(directory: Path) -> list[str]:
    proc = _git(directory, "status", "--porcelain", "-z", check=False, text=False)
    if proc.returncode != 0 or not proc.stdout:
        return []
    tokens = proc.stdout.split(b"\0")
    paths: list[str] = []
    idx = 0
    while idx < len(tokens):
        raw = tokens[idx]
        idx += 1
        if len(raw) < 4:
            continue
        status = raw[:2].decode("ascii", errors="replace")
        paths.append(raw[3:].decode("utf-8", errors="replace"))
        if "R" in status or "C" in status:
            idx += 1
    return paths


def _ahead_commit_count(worktree_path: Path, base_commit: str) -> int:
    proc = _git(worktree_path, "rev-list", "--count", f"{base_commit}..HEAD", check=False)
    try:
        return max(0, int(proc.stdout.strip())) if proc.returncode == 0 else 0
    except ValueError:
        return 0


def _current_branch(worktree_path: Path) -> str | None:
    proc = _git(worktree_path, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
    return proc.stdout.strip() or None if proc.returncode == 0 else None


def _resolve_effective_cwd(worktree_path: Path, relative_subpath: str) -> tuple[Path, bool]:
    root = worktree_path.resolve()
    if not relative_subpath:
        return root, False
    candidate = root / Path(*relative_subpath.split("/"))
    if candidate.is_dir() and not candidate.is_symlink():
        resolved = candidate.resolve()
        if _is_same_or_within(resolved, root):
            return resolved, False
    return root, True


def _read_meta(meta_file: Path) -> WorktreeMeta | None:
    try:
        return WorktreeMeta.from_dict(json.loads(meta_file.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None


def _write_meta_atomic(meta_file: Path, meta: WorktreeMeta) -> None:
    meta_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _assert_no_symlink(meta_file.parent, "metadata directory")
    _assert_no_symlink(meta_file, "metadata file")
    payload = (json.dumps(meta.to_dict(), indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=meta_file.parent, prefix=".meta-", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, meta_file)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def bind_worktree_owner(
    meta: WorktreeMeta, owner_id: str | None, *, config_dir: Path | str | None = None
) -> WorktreeMeta:
    """Persist (or clear with ``None``) ``owner_id`` on a managed worktree metadata record."""
    cfg = resolve_config_dir(config_dir)
    _, _, _, _, meta_file = _check_bucket_paths(cfg, compute_repo_key(meta.common_dir), meta.name)
    assert meta_file is not None
    updated = replace(meta, owner_id=owner_id)
    if meta_file.is_file():
        _write_meta_atomic(meta_file, updated)
    return updated


# ---- .worktreeinclude bounded copy ----------------------------------------------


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
        git_timeout=_GIT_TIMEOUT_S,
    )


# ---- active session lock inspection ---------------------------------------------


def _active_session_ids_for_worktree(meta: WorktreeMeta, config_dir: Path) -> tuple[str, ...]:
    active: set[str] = set()
    wt_root = meta.worktree_path.resolve() if meta.worktree_path.exists() else meta.worktree_path
    persisted_cwds: dict[str, str] = {}
    db_path = config_dir / DB_FILENAME
    if db_path.is_file():
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
            rows = conn.execute("SELECT session_id, cwd FROM sessions").fetchall()
        except sqlite3.Error:
            rows = []
        finally:
            if conn is not None:
                conn.close()
        for sid, cwd in rows:
            if isinstance(sid, str) and isinstance(cwd, str):
                persisted_cwds[sid] = cwd
                p = Path(cwd).resolve() if Path(cwd).exists() else Path(cwd)
                if _is_same_or_within(p, wt_root):
                    with contextlib.suppress(SnowError):
                        if is_session_locked(sid, base_dir=config_dir):
                            active.add(sid)
    # Trust meta.owner_id only when that session is not yet persisted in SQLite
    # (turn-0 session); once persisted, sessions.cwd is authoritative so exiting
    # the worktree immediately clears occupancy even while the session stays open.
    if meta.owner_kind == "session" and meta.owner_id and meta.owner_id not in persisted_cwds:
        with contextlib.suppress(SnowError):
            if is_session_locked(meta.owner_id, base_dir=config_dir):
                active.add(meta.owner_id)
    return tuple(sorted(active))


# ---- core lifecycle operations --------------------------------------------------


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
    git_wts = _list_git_worktrees(repo.repo_root)
    existing = _read_meta(meta_file) if meta_file.is_file() else None
    wt_res = wt_path.resolve() if wt_path.exists() else None
    matched = next((w for w in git_wts if w.path == wt_res), None) if wt_res else None
    same_repo = (
        existing is not None
        and wt_path.is_dir()
        and matched is not None
        and existing.common_dir.resolve() == repo.common_dir
    )
    if same_repo:
        assert existing is not None and matched is not None
        if explicit_branch and existing.branch != target_branch:
            raise SnowError(
                "worktree_conflict", f"Worktree {slug!r} already uses branch {existing.branch!r}."
            )
        if matched.branch != existing.branch:
            actual = f"branch {matched.branch!r}" if matched.branch is not None else "detached HEAD"
            raise SnowError(
                "worktree_conflict",
                f"Worktree {slug!r} is on {actual}, expected {existing.branch!r}.",
            )
        if base_ref is not None:
            req = _resolve_commit(repo.repo_root, base_ref)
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
    in_use = next((w for w in git_wts if w.branch == target_branch), None)
    if in_use is not None:
        raise SnowError(
            "worktree_branch_in_use",
            f"Branch {target_branch!r} is already checked out in worktree {in_use.path}.",
            details={"branch": target_branch, "checked_out_at": str(in_use.path)},
        )
    if _branch_exists(repo.repo_root, target_branch):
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
    _, bucket, meta_dir, wt_path, meta_file = _check_bucket_paths(cfg, repo.repo_key, slug)
    assert wt_path is not None and meta_file is not None

    target_branch = validate_branch_name(
        repo.repo_root, branch or default_worktree_branch(slug, owner_kind=owner_kind)
    )
    dirty_origin = bool(_git_status_paths(repo.repo_root))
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
    base_commit = _resolve_commit(repo.repo_root, eff_base)
    bucket.mkdir(parents=True, exist_ok=True, mode=0o700)
    meta_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    _check_bucket_paths(cfg, repo.repo_key, slug)

    _git(repo.repo_root, "worktree", "add", "-b", target_branch, str(wt_path), base_commit)
    try:
        resolved_wt = wt_path.resolve()
        meta = WorktreeMeta(
            slug, resolved_wt, target_branch, eff_base, base_commit, repo.repo_root,
            repo.origin_cwd, repo.relative_subpath, repo.common_dir,
            owner_kind, owner_id, _now_iso(),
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
        _git(repo_root, "worktree", "remove", "--force", str(wt_path), check=False)
    if wt_path.exists() and not wt_path.is_symlink():
        with contextlib.suppress(OSError):
            shutil.rmtree(wt_path)
    with contextlib.suppress(SnowError, OSError):
        _git(repo_root, "worktree", "prune", check=False)
    with contextlib.suppress(SnowError, OSError):
        _git(repo_root, "branch", "-D", branch, check=False)
    with contextlib.suppress(OSError):
        meta_file.unlink(missing_ok=True)


def inspect_worktree(meta: WorktreeMeta, *, config_dir: Path | str | None = None) -> WorktreeStatus:
    """Inspect a managed worktree's filesystem, git and session-lock state."""
    cfg = resolve_config_dir(config_dir)
    exists = meta.worktree_path.is_dir() and not meta.worktree_path.is_symlink()
    if exists:
        paths = _git_status_paths(meta.worktree_path)
        dirty, changed = bool(paths), tuple(paths[:MAX_REPORTED_CHANGED_FILES])
        ahead = _ahead_commit_count(meta.worktree_path, meta.base_commit)
        branch = _current_branch(meta.worktree_path)
    else:
        dirty, changed, ahead, branch = False, (), 0, None
    return WorktreeStatus(
        meta, exists, dirty, ahead, branch, _active_session_ids_for_worktree(meta, cfg), changed
    )


def list_worktrees(
    origin_cwd: Path | str, *, config_dir: Path | str | None = None
) -> tuple[WorktreeStatus, ...]:
    """List all Snow-managed worktrees belonging to ``origin_cwd``'s repository."""
    repo, cfg = detect_git_repo(origin_cwd), resolve_config_dir(config_dir)
    _, _, meta_dir, _, _ = _check_bucket_paths(cfg, repo.repo_key)
    if not meta_dir.is_dir():
        return ()
    out: list[WorktreeStatus] = []
    for entry in sorted(meta_dir.iterdir(), key=lambda p: p.name):
        if entry.name.startswith(".") or entry.suffix != ".json" or entry.is_symlink():
            continue
        meta = _read_meta(entry)
        if meta is not None and meta.common_dir.resolve() == repo.common_dir:
            out.append(inspect_worktree(meta, config_dir=cfg))
    return tuple(out)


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
    _, _, _, _, meta_file = _check_bucket_paths(cfg, repo.repo_key, slug)
    assert meta_file is not None
    meta = _read_meta(meta_file) if meta_file.is_file() else None
    if meta is None or meta.common_dir.resolve() != repo.common_dir:
        raise SnowError(
            "worktree_not_found",
            f"Managed worktree {slug!r} was not found for repository {repo.repo_root}.",
            next_steps=("Run 'snow agent worktree list' to see managed worktrees.",),
            details={"name": slug},
        )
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
    if st.exists:
        wt_res = meta.worktree_path.resolve()
        registered = any(w.path == wt_res for w in _list_git_worktrees(repo.repo_root))
        if registered:
            args = ("worktree", "remove", "--force", str(meta.worktree_path)) if force else (
                "worktree", "remove", str(meta.worktree_path),
            )
            _git(repo.repo_root, *args)
        else:
            shutil.rmtree(meta.worktree_path)
            _git(repo.repo_root, "worktree", "prune", check=False)
    else:
        _git(repo.repo_root, "worktree", "prune", check=False)

    branch_deleted = False
    if delete_branch and _branch_exists(repo.repo_root, meta.branch):
        same_tip = _branch_tip(repo.repo_root, meta.branch) == meta.base_commit
        _git(repo.repo_root, "branch", "-D" if (force or same_tip) else "-d", meta.branch)
        branch_deleted = True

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
    _, _, meta_dir, _, _ = _check_bucket_paths(cfg, repo.repo_key)
    _git(repo.repo_root, "worktree", "prune")
    registered = {w.path for w in _list_git_worktrees(repo.repo_root)}
    pruned: list[str] = []
    if meta_dir.is_dir():
        for entry in sorted(meta_dir.iterdir(), key=lambda p: p.name):
            if entry.name.startswith(".") or entry.suffix != ".json" or entry.is_symlink():
                continue
            meta = _read_meta(entry)
            if meta is None:
                entry.unlink(missing_ok=True)
                pruned.append(entry.stem)
                continue
            if meta.common_dir.resolve() != repo.common_dir:
                continue
            exists = meta.worktree_path.is_dir() and not meta.worktree_path.is_symlink()
            live = exists and meta.worktree_path.resolve() in registered
            if live or _active_session_ids_for_worktree(meta, cfg):
                continue
            entry.unlink(missing_ok=True)
            pruned.append(meta.name)
    log_event("agent_worktree_pruned", count=len(pruned))
    return {"pruned": pruned, "count": len(pruned)}


# ---- write-boundary guard & primer/env formatting -------------------------------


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
    if _is_same_or_within(resolved, active_root):
        return None
    origin_root, common_dir = worktree.origin_repo_root.resolve(), worktree.common_dir.resolve()
    if _is_same_or_within(resolved, origin_root) or _is_same_or_within(resolved, common_dir):
        return ("worktree_origin_write_blocked", _blocked_write_message(worktree, resolved))
    probe = active_root if active_root.is_dir() else (
        origin_root if origin_root.is_dir() else common_dir
    )
    if probe.is_dir():
        for entry in _list_git_worktrees(probe):
            if entry.path != active_root and _is_same_or_within(resolved, entry.path):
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


# ---- EnterWorktree schema codec & preview ---------------------------------------


def parse_enter_worktree(params: object) -> EnterWorktreeArgs:
    """Validate ``EnterWorktree`` tool arguments; raise :class:`InvalidParams` on error."""
    if not isinstance(params, dict):
        raise InvalidParams("Tool parameters must be a JSON object.")
    unknown = sorted(set(params) - {"name", "reason", "base_ref"})
    if unknown:
        joined = ", ".join(map(repr, unknown))
        raise InvalidParams(f"{ENTER_WORKTREE_TOOL}: unknown parameter(s) {joined}.")
    raw_reason = params.get("reason")
    if not isinstance(raw_reason, str) or not raw_reason.strip():
        raise InvalidParams(f"{ENTER_WORKTREE_TOOL}: 'reason' must be a non-empty string.")
    if len(raw_reason) > MAX_ENTER_WORKTREE_REASON_CHARS:
        raise InvalidParams(
            f"{ENTER_WORKTREE_TOOL}: 'reason' must be at most"
            f" {MAX_ENTER_WORKTREE_REASON_CHARS} characters."
        )
    name: str | None = None
    if params.get("name") is not None:
        if not isinstance(params["name"], str):
            raise InvalidParams(f"{ENTER_WORKTREE_TOOL}: 'name' must be a string.")
        try:
            name = validate_worktree_name(params["name"])
        except SnowError as err:
            raise InvalidParams(err.message) from err
    base_ref: str | None = None
    if params.get("base_ref") is not None:
        raw_base = params["base_ref"]
        if not isinstance(raw_base, str) or not raw_base.strip():
            raise InvalidParams(f"{ENTER_WORKTREE_TOOL}: 'base_ref' must be a non-empty string.")
        if len(raw_base) > MAX_ENTER_WORKTREE_BASE_REF_CHARS:
            raise InvalidParams(
                f"{ENTER_WORKTREE_TOOL}: 'base_ref' must be at most"
                f" {MAX_ENTER_WORKTREE_BASE_REF_CHARS} characters."
            )
        base_ref = raw_base.strip()
        if base_ref.startswith("-") or _CONTROL_RE.search(base_ref):
            raise InvalidParams(f"{ENTER_WORKTREE_TOOL}: invalid 'base_ref' {raw_base!r}.")
    return EnterWorktreeArgs(name=name, reason=raw_reason.strip(), base_ref=base_ref)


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
    _, _, _, wt_path, meta_file = _check_bucket_paths(cfg, repo.repo_key, slug)
    assert wt_path is not None and meta_file is not None
    branch = validate_branch_name(
        repo.repo_root, default_worktree_branch(slug, owner_kind="session")
    )
    eff_base = base_ref if base_ref is not None else "HEAD"
    base_commit = _resolve_commit(repo.repo_root, eff_base)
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
        "dirty_origin": bool(_git_status_paths(repo.repo_root)),
        "attaching": existing is not None,
    }


def enter_worktree_result(answer: dict[str, Any] | None) -> dict[str, Any]:
    """Encode the host's response to an ``EnterWorktree`` request as a tool envelope."""
    if answer is None:
        return {
            "ok": True,
            "data": {
                "approved": False,
                "status": "cancelled",
                "note": "The user cancelled the worktree request. Stay in the current workspace.",
            },
        }
    if not answer.get("approved"):
        err = answer.get("error")
        if err:
            raw_code = err.get("code") if isinstance(err, dict) else answer.get("error_code")
            raw_msg = err.get("message") if isinstance(err, dict) else err
            code = str(raw_code or "worktree_enter_failed")
            msg = str(raw_msg or "Entering the worktree failed.")
            return {"ok": False, "error": {"code": code, "message": msg}}
        return {
            "ok": True,
            "data": {
                "approved": False,
                "status": str(answer.get("status") or "rejected"),
                "note": (
                    "The user declined to enter a worktree. Stay in the current workspace"
                    " before making edits."
                ),
            },
        }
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
