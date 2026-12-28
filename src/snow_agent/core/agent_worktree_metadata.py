"""Worktree records and the managed metadata directory beside each checkout."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .agent_worktree_git import RepoIdentity, compute_repo_key
from .config import resolve_config_dir
from .config_yaml import atomic_write_yaml
from .errors import SnowError
from .platform_fs import is_symlink_or_junction, same_path

WORKTREES_DIRNAME = "worktrees"
META_DIRNAME = ".meta"
WORKTREE_ENV_VARS: tuple[str, ...] = (
    "SNOW_WORKTREE_NAME",
    "SNOW_WORKTREE_PATH",
    "SNOW_WORKTREE_BRANCH",
    "SNOW_WORKTREE_ORIGIN",
)


def _req_strs(data: Mapping[str, Any], keys: tuple[str, ...], label: str) -> None:
    if not isinstance(data, Mapping):
        raise ValueError(f"{label} must be a mapping.")
    for key in keys:
        if not isinstance(data.get(key), str) or not data[key]:
            raise ValueError(f"{label} field {key!r} must be a non-empty string.")


_CTX_STR_KEYS = (
    "name", "worktree_path", "branch", "base_ref", "base_commit",
    "origin_repo_root", "origin_cwd", "common_dir",
)
_META_STR_KEYS = (*_CTX_STR_KEYS, "owner_kind", "created_at")


@dataclass(frozen=True)
class _WorktreeIdentity:
    name: str
    worktree_path: Path
    branch: str
    base_ref: str
    base_commit: str
    origin_repo_root: Path
    origin_cwd: Path


@dataclass(frozen=True)
class WorktreeContext(_WorktreeIdentity):
    """Immutable runtime context of an active isolated worktree."""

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
        doc = {key: str(getattr(self, key)) for key in _CTX_STR_KEYS}
        return {**doc, "managed": bool(self.managed)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WorktreeContext:
        """Reconstruct a :class:`WorktreeContext` from a persisted dictionary."""
        _req_strs(data, _CTX_STR_KEYS, "Worktree context")
        managed = data.get("managed", True)
        if not isinstance(managed, bool):
            raise ValueError("Worktree context field 'managed' must be a boolean.")
        return cls(**_context_fields(data), managed=managed)


def _context_fields(data: Mapping[str, Any]) -> dict[str, Any]:
    fields = {key: data[key] for key in _CTX_STR_KEYS}
    for key in ("worktree_path", "origin_repo_root", "origin_cwd", "common_dir"):
        fields[key] = Path(fields[key])
    return fields


@dataclass(frozen=True)
class WorktreeMeta(_WorktreeIdentity):
    """On-disk metadata at ``<config_dir>/worktrees/<repo-key>/.meta/<name>.json``."""

    relative_subpath: str
    common_dir: Path
    owner_kind: str
    owner_id: str | None
    created_at: str

    def check_target(self, name: str, path: Path) -> None:
        if self.name != name or self.worktree_path != path.resolve():
            raise SnowError("worktree_invalid_path", f"Metadata does not match worktree {name!r}.")

    @classmethod
    def from_context(cls, ctx: WorktreeContext) -> WorktreeMeta:
        """Use the session snapshot for inspection if the metadata file is missing."""
        return cls(
            **{key: getattr(ctx, key) for key in _CTX_STR_KEYS},
            relative_subpath="", owner_kind="session", owner_id=None, created_at="",
        )

    def to_context(self, *, managed: bool = True) -> WorktreeContext:
        return WorktreeContext(**{k: getattr(self, k) for k in _CTX_STR_KEYS}, managed=managed)

    def to_dict(self) -> dict[str, Any]:
        return {key: str(getattr(self, key)) for key in _META_STR_KEYS} | {
            "relative_subpath": self.relative_subpath, "owner_id": self.owner_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WorktreeMeta:
        _req_strs(data, _META_STR_KEYS, "Worktree metadata")
        rel, owner_id = data.get("relative_subpath", ""), data.get("owner_id")
        if not isinstance(rel, str):
            raise ValueError("Worktree metadata field 'relative_subpath' must be a string.")
        if owner_id is not None and not isinstance(owner_id, str):
            raise ValueError("Worktree metadata field 'owner_id' must be a string or null.")
        return cls(
            **_context_fields(data), relative_subpath=rel, owner_id=owner_id,
            owner_kind=data["owner_kind"], created_at=data["created_at"],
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


def worktrees_root_dir(config_dir: Path | str | None = None) -> Path:
    """Return ``<config_dir>/worktrees``."""
    return resolve_config_dir(config_dir) / WORKTREES_DIRNAME


def _assert_no_symlink(path: Path, label: str) -> None:
    if is_symlink_or_junction(path):
        raise SnowError(
            "worktree_invalid_path",
            f"Refusing to use symbolic link for worktree {label}: {path}.",
            next_steps=(f"Remove the symbolic link at {path} and use a real directory.",),
            details={"path": str(path), "label": label},
        )


def metadata_dir(config_dir: Path, repo_key: str) -> Path:
    root = config_dir / WORKTREES_DIRNAME
    bucket = root / repo_key
    _assert_no_symlink(root, "root directory")
    _assert_no_symlink(bucket, "repository bucket")
    _assert_no_symlink(bucket / META_DIRNAME, "metadata directory")
    return bucket / META_DIRNAME


def target_paths(config_dir: Path, repo_key: str, name: str) -> tuple[Path, Path]:
    meta_dir = metadata_dir(config_dir, repo_key)
    bucket = meta_dir.parent
    wt_path, meta_file = bucket / name, meta_dir / f"{name}.json"
    _assert_no_symlink(wt_path, "target path")
    _assert_no_symlink(meta_file, "metadata file")
    if ".git" in wt_path.parts:
        raise SnowError(
            "worktree_invalid_path", f"Worktree path must not contain '.git': {wt_path}."
        )
    return wt_path, meta_file


def is_managed_worktree_path(path: Path | str, *, config_dir: Path | str | None = None) -> bool:
    """Whether ``path`` lies under ``<config_dir>/worktrees``."""
    wt_root = worktrees_root_dir(config_dir)
    try:
        r_root, r_path = wt_root.resolve(), Path(path).resolve()
    except OSError:
        return False
    return r_path != r_root and r_path.is_relative_to(r_root)


def find_worktree_by_path(
    path: Path | str, *, config_dir: Path | str | None = None
) -> WorktreeMeta | None:
    """Return the :class:`WorktreeMeta` owning ``path`` if it is inside a managed worktree."""
    wt_root = worktrees_root_dir(config_dir)
    if is_symlink_or_junction(wt_root) or not wt_root.is_dir():
        return None
    try:
        rel = Path(path).resolve().relative_to(wt_root.resolve())
    except (OSError, ValueError):
        return None
    if len(rel.parts) < 2 or rel.parts[1] == META_DIRNAME:
        return None
    meta_file = wt_root / rel.parts[0] / META_DIRNAME / f"{rel.parts[1]}.json"
    return read_meta(meta_file)


def read_meta(meta_file: Path) -> WorktreeMeta | None:
    if is_symlink_or_junction(meta_file) or not meta_file.is_file():
        return None
    try:
        return WorktreeMeta.from_dict(json.loads(meta_file.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None


def write_meta_atomic(meta_file: Path, meta: WorktreeMeta) -> None:
    meta_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _assert_no_symlink(meta_file.parent, "metadata directory")
    _assert_no_symlink(meta_file, "metadata file")
    atomic_write_yaml(meta_file, json.dumps(meta.to_dict(), indent=2, sort_keys=True) + "\n")


def bind_worktree_owner(
    meta: WorktreeMeta, owner_id: str | None, *, config_dir: Path | str | None = None
) -> WorktreeMeta:
    """Persist (or clear with ``None``) ``owner_id`` on a managed worktree metadata record."""
    cfg = resolve_config_dir(config_dir)
    _, meta_file = target_paths(cfg, compute_repo_key(meta.common_dir), meta.name)
    updated = replace(meta, owner_id=owner_id)
    if meta_file.is_file():
        write_meta_atomic(meta_file, updated)
    return updated


def metadata_entries(
    directory: Path, repo: RepoIdentity,
) -> Iterator[tuple[Path, WorktreeMeta | None]]:
    if not directory.is_dir():
        return
    for path in sorted(directory.iterdir()):
        if path.name.startswith(".") or path.suffix != ".json" or is_symlink_or_junction(path):
            continue
        meta = read_meta(path)
        if meta is None or same_path(meta.common_dir, repo.common_dir):
            yield path, meta
