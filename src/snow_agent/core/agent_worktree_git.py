"""Git repository identity and worktree plumbing for built-in agent isolation."""

from __future__ import annotations

import hashlib
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import SnowError
from .platform_fs import path_key

_REPO_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

GIT_TIMEOUT_S = 60.0


@dataclass(frozen=True)
class RepoIdentity:
    """Normalized git repository identity for a working directory."""

    repo_root: Path
    common_dir: Path
    repo_key: str
    origin_cwd: Path
    relative_subpath: str


def git(
    cwd: Path, *args: str, check: bool = True, text: bool = True
) -> subprocess.CompletedProcess[Any]:
    """Run one git command with explicit argv (never a shell)."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=text,
            encoding="utf-8" if text else None,
            errors="replace" if text else None,
            timeout=GIT_TIMEOUT_S,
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


def valid_ref_argument(ref: str) -> bool:
    return (
        isinstance(ref, str) and bool(ref)
        and not ref.startswith("-") and not _CONTROL_RE.search(ref)
    )


def validate_branch_name(repo_root: Path, branch: str) -> str:
    """Validate a branch name via ``git check-ref-format --branch``."""
    if not valid_ref_argument(branch):
        raise SnowError("invalid_arguments", f"Invalid worktree branch name {branch!r}.")
    if git(repo_root, "check-ref-format", "--branch", branch, check=False).returncode != 0:
        raise SnowError(
            "invalid_arguments",
            f"Branch name {branch!r} is not a valid git branch reference.",
            next_steps=("Use a simpler worktree name containing letters, digits, '-' or '_'.",),
        )
    return branch


def compute_repo_key(common_dir: Path) -> str:
    """Compute ``<repo-basename>-<sha256(real_common_dir)[:12]>``."""
    real_common = Path(path_key(common_dir))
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
    top = git(origin_cwd, "rev-parse", "--show-toplevel", check=False)
    if top.returncode != 0 or not top.stdout.strip():
        raise SnowError(
            "worktree_not_git",
            f"Directory {origin_cwd} is not inside a git repository.",
            next_steps=("Initialize or switch to a git repository before using worktrees.",),
        )
    common = git(
        origin_cwd, "rev-parse", "--path-format=absolute", "--git-common-dir", check=False
    )
    if common.returncode != 0 or not common.stdout.strip():
        raise SnowError("worktree_not_git", f"Could not determine git common dir for {origin_cwd}.")
    repo_root = Path(top.stdout.strip()).resolve()
    raw_common = Path(common.stdout.strip())
    common_dir = (origin_cwd / raw_common).resolve()
    subpath = ""
    if origin_cwd.is_relative_to(repo_root):
        subpath = "/".join(origin_cwd.relative_to(repo_root).parts)
    return RepoIdentity(repo_root, common_dir, compute_repo_key(common_dir), origin_cwd, subpath)


def git_worktrees(repo: Path) -> dict[Path, str | None]:
    """Map registered paths to branches, keeping detached checkouts as None."""
    proc = git(repo, "worktree", "list", "--porcelain", "-z", check=False, text=False)
    if proc.returncode:
        return {}
    entries = {}
    for record in proc.stdout.decode("utf-8", "surrogateescape").split("\0\0"):
        fields = dict(line.partition(" ")[::2] for line in record.split("\0"))
        if "worktree" in fields:
            path = Path(fields["worktree"])
            branch = fields.get("branch", "").removeprefix("refs/heads/")
            entries[path.resolve() if path.exists() else path] = branch or None
    return entries


def resolve_commit(repo_root: Path, ref: str) -> str:
    if not valid_ref_argument(ref):
        raise SnowError("invalid_arguments", f"Invalid git base ref {ref!r}.")
    proc = git(repo_root, "rev-parse", "--verify", f"{ref}^{{commit}}", check=False)
    commit = proc.stdout.strip()
    if proc.returncode != 0 or len(commit) < 7:
        raise SnowError(
            "invalid_arguments",
            f"Base ref {ref!r} could not be resolved to a commit in {repo_root}.",
            next_steps=("Verify the ref exists and the repository has at least one commit.",),
            details={"base_ref": ref},
        )
    return commit


def branch_tip(repo_root: Path, branch: str) -> str | None:
    proc = git(repo_root, "rev-parse", "--verify", f"refs/heads/{branch}", check=False)
    return None if proc.returncode else proc.stdout.strip() or None


def git_status_paths(directory: Path) -> list[str]:
    proc = git(directory, "status", "--porcelain", "-z", check=False, text=False)
    if proc.returncode:
        return []
    paths = []
    tokens = iter(proc.stdout.split(b"\0"))
    for raw in tokens:
        if len(raw) < 4:
            continue
        paths.append(raw[3:].decode("utf-8", errors="replace"))
        if b"R" in raw[:2] or b"C" in raw[:2]:
            next(tokens, None)  # The old path follows a rename/copy in -z format.
    return paths


def ahead_commit_count(worktree_path: Path, base_commit: str) -> int:
    proc = git(worktree_path, "rev-list", "--count", f"{base_commit}..HEAD", check=False)
    try:
        return max(0, int(proc.stdout.strip())) if proc.returncode == 0 else 0
    except ValueError:
        return 0


def current_branch(worktree_path: Path) -> str | None:
    proc = git(worktree_path, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
    return None if proc.returncode else proc.stdout.strip() or None
