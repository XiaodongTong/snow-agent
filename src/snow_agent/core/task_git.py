"""Git project boundary for delegated tasks: discovery, preflight, controlled
commits and finalization checks.

All git access goes through explicit argv (never a shell). Snow never runs
reset/clean/stash/push/amend; workspaces with unowned changes are blocked,
not cleaned.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import SnowError

_GIT_TIMEOUT_S = 60.0
VALIDATION_TIMEOUT_S = 900.0

# Operations that mean "a merge/rebase/... is in progress" inside the git dir.
_IN_PROGRESS_MARKERS = (
    "MERGE_HEAD",
    "MERGE_MSG",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "BISECT_LOG",
    "rebase-merge",
    "rebase-apply",
)


def run_git(repo: Path, *args: str, env_extra: dict[str, str] | None = None) -> str:
    """Run one git command in ``repo``; a non-zero exit raises a SnowError."""
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_S,
            env=env,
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
            next_steps=("Check the repository state manually.",),
        ) from err
    if proc.returncode != 0:
        raise SnowError(
            "git_failed",
            f"git {' '.join(args)} failed with exit code {proc.returncode}.",
            next_steps=("Check the repository state manually.",),
            details={"stderr": proc.stderr.strip()[-2000:]},
        )
    return proc.stdout


@dataclass
class RepoInfo:
    """One managed repository inside the project workspace."""

    repo_path: str
    git_dir: str
    common_dir: str
    baseline_head: str
    baseline_branch: str | None


def _has_git_entry(path: Path) -> bool:
    return (path / ".git").exists()


_SKIP_DIRS = {
    "node_modules", ".venv", "venv", ".tox", ".mypy_cache", ".pytest_cache",
    "build", "dist", "target", "__pycache__", ".git",
}
_MAX_DISCOVER_DEPTH = 8


def discover_repos(root: Path) -> list[RepoInfo]:
    """Find the root repo plus independent nested repos under ``root``.

    Symbolic links are never followed and bulky dependency/cache directories
    are pruned. Repositories whose index registers a gitlink (submodule or
    embedded repo) are rejected with the specific limitation instead of being
    skipped.
    """
    root = root.resolve()
    if not root.is_dir():
        raise SnowError(
            "invalid_cwd",
            f"The project directory {str(root)!r} does not exist or is not a directory.",
            next_steps=("Check the --cwd path on the execution host.",),
        )
    repo_dirs: list[Path] = []
    if _has_git_entry(root):
        repo_dirs.append(root)
    current: list[tuple[Path, int]] = [(root, 0)]
    while current:
        nxt: list[tuple[Path, int]] = []
        for directory, depth in current:
            if depth >= _MAX_DISCOVER_DEPTH:
                continue
            try:
                entries = sorted(os.scandir(directory), key=lambda e: e.name)
            except OSError:
                continue
            for entry in entries:
                if entry.is_symlink() or entry.name in _SKIP_DIRS:
                    continue
                if not entry.is_dir(follow_symlinks=False):
                    continue
                child = Path(entry.path)
                if _has_git_entry(child):
                    repo_dirs.append(child)
                nxt.append((child, depth + 1))
        current = nxt
    if not repo_dirs:
        raise SnowError(
            "project_not_git",
            f"No git repository was found under {str(root)!r}.",
            next_steps=(
                "Delegated code-change tasks need a git repository so Snow can"
                " record baselines and create verified commits.",
            ),
        )
    repos: list[RepoInfo] = []
    for repo_dir in sorted(repo_dirs, key=lambda p: str(p)):
        identity = repo_identity(repo_dir)
        staged = run_git(repo_dir, "ls-files", "-s")
        gitlinks = [
            line.split("\t", 1)[1]
            for line in staged.splitlines()
            if line.startswith("160000")
        ]
        if gitlinks:
            raise SnowError(
                "submodule_unsupported",
                f"Repository {str(repo_dir)!r} registers submodules or embedded repos"
                f" (gitlinks): {', '.join(gitlinks[:5])}.",
                next_steps=(
                    "First-phase delegation does not orchestrate parent/child gitlink"
                    " commits; remove the submodule from the index or delegate a"
                    " workspace without it.",
                ),
            )
        head = run_git(repo_dir, "rev-parse", "HEAD")
        branch = _current_branch(repo_dir)
        repos.append(
            RepoInfo(
                repo_path=str(repo_dir),
                git_dir=identity[0],
                common_dir=identity[1],
                baseline_head=head.strip(),
                baseline_branch=branch,
            )
        )
    return repos


def _current_branch(repo: Path) -> str | None:
    try:
        return run_git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip() or None
    except SnowError:
        return None


def repo_identity(repo: Path) -> tuple[str, str]:
    """Return ``(git_dir, common_dir)``; aliased worktrees share identity."""
    git_dir = Path(run_git(repo, "rev-parse", "--absolute-git-dir").strip()).resolve()
    common_dir = Path(run_git(repo, "rev-parse", "--git-common-dir").strip()).resolve()
    return str(git_dir), str(common_dir)


def preflight_repo(repo: RepoInfo) -> None:
    """Reject unowned changes and in-progress git operations."""
    repo_path = Path(repo.repo_path)
    status = run_git(repo_path, "status", "--porcelain")
    if status.strip():
        raise SnowError(
            "worktree_not_clean",
            f"Repository {repo.repo_path!r} has uncommitted changes.",
            next_steps=(
                "Commit or stash them yourself, then submit or resume the task;"
                " Snow never resets or cleans a workspace.",
            ),
            details={"status": status.strip()[-2000:]},
        )
    git_dir = Path(repo.git_dir)
    for marker in _IN_PROGRESS_MARKERS:
        if (git_dir / marker).exists():
            raise SnowError(
                "git_operation_in_progress",
                f"Repository {repo.repo_path!r} has an unfinished git operation"
                f" ({marker}).",
                next_steps=("Finish or abort the operation, then resume the task.",),
            )


def status_changes(repo_path: Path) -> list[dict[str, str]]:
    """Parse ``git status`` into change records, NUL-safe.

    Uses ``-z`` with ``core.quotepath=false`` so renamed and non-ASCII paths
    survive verbatim; a rename contributes both its old and new path.
    """
    raw = run_git(
        repo_path,
        "-c",
        "core.quotepath=false",
        "status",
        "--porcelain",
        "-z",
        "--untracked-files=all",
    )
    entries = raw.split("\0")
    changes: list[dict[str, str]] = []
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if not entry:
            continue
        code = entry[:2]
        path = entry[3:]
        if not path:
            continue
        changes.append({"status": code, "path": path})
        if code[0] in ("R", "C") and index < len(entries):
            origin = entries[index]
            index += 1
            if origin:
                changes.append({"status": code, "path": origin})
    return changes


@dataclass
class RepoSnapshot:
    """Frozen workspace state used as the validation and commit object."""

    repo_path: str
    head: str
    candidate_tree: str
    changes: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_path": self.repo_path,
            "head": self.head,
            "candidate_tree": self.candidate_tree,
            "changes": self.changes,
        }


def snapshot_repo(repo_path: Path) -> RepoSnapshot:
    """Freeze HEAD, changed files and the candidate tree of the workspace.

    The candidate tree is computed through a temporary index, so the real
    staging area is never touched.
    """
    head = run_git(repo_path, "rev-parse", "HEAD").strip()
    changes = status_changes(repo_path)
    with tempfile.TemporaryDirectory(prefix="snow-idx-") as tmp:
        index = Path(tmp) / "idx"
        env = {"GIT_INDEX_FILE": str(index)}
        run_git(repo_path, "read-tree", "HEAD", env_extra=env)
        run_git(repo_path, "add", "-A", "--", ".", env_extra=env)
        candidate = run_git(repo_path, "write-tree", env_extra=env).strip()
    return RepoSnapshot(
        repo_path=str(repo_path), head=head, candidate_tree=candidate, changes=changes
    )


def diff_id(snapshot: RepoSnapshot) -> str:
    payload = snapshot.candidate_tree + "|" + snapshot.head + "|" + "|".join(
        f"{c['status']}:{c['path']}" for c in snapshot.changes
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def changed_paths(snapshots: list[RepoSnapshot]) -> dict[str, list[str]]:
    return {
        snapshot.repo_path: [change["path"] for change in snapshot.changes]
        for snapshot in snapshots
    }


def _deny_validation_argv(argv: list[str]) -> str | None:
    banned = {
        "sudo", "doas", "su", "pkexec", "osascript", "rm", "shred", "dd", "mkfs",
        "shutdown", "reboot", "kill", "pkill", "killall", "launchctl", "systemctl",
        "git", "curl", "wget",
    }
    shells = {"sh", "bash", "zsh", "fish", "csh", "tcsh", "ksh", "dash"}
    if not argv:
        return "the command is empty"
    program = os.path.basename(argv[0])
    if program in banned:
        return f"{program} is not an accepted validation command"
    if program in shells and "-c" in argv:
        return "shell -c strings are not accepted; use the project's explicit entry point"
    if any("\x00" in part for part in argv):
        return "the command contains NUL bytes"
    return None


def run_validation_command(
    repo_path: Path, argv: list[str], *, timeout_s: float = VALIDATION_TIMEOUT_S
) -> dict[str, Any]:
    """Execute one verified validation command with a direct exec (no shell).

    The environment disables bytecode caches so test-generated ``__pycache__``
    cannot masquerade as source drift in the post-run snapshot comparison.
    """
    reason = _deny_validation_argv(argv)
    if reason:
        raise SnowError(
            "invalid_validation_command",
            f"The validation command was rejected: {reason}.",
            next_steps=(
                "Validation commands come from the project instructions or the plan;"
                " use the project's normal test/build entry point as a direct argv.",
            ),
            details={"argv": argv},
        )
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    try:
        proc = subprocess.run(
            argv,
            cwd=str(repo_path),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env=env,
        )
    except FileNotFoundError:
        return {
            "argv": argv,
            "repo": str(repo_path),
            "exit_code": 127,
            "duration_ms": 0,
            "summary": "program not found",
        }
    except subprocess.TimeoutExpired:
        return {
            "argv": argv,
            "repo": str(repo_path),
            "exit_code": None,
            "duration_ms": int(timeout_s * 1000),
            "summary": "timed out",
        }
    tail = ((proc.stdout or "") + (proc.stderr or ""))[-4000:]
    return {
        "argv": argv,
        "repo": str(repo_path),
        "exit_code": proc.returncode,
        "duration_ms": 0,
        "summary": tail,
    }


def controlled_commit(
    repo_path: Path,
    *,
    expected_head: str,
    expected_candidate_tree: str,
    expected_changes: list[dict[str, str]],
    message_path: Path,
    commit_label: str,
) -> dict[str, Any]:
    """Stage exactly the validated paths and create one plain commit.

    Checks HEAD, candidate tree and change list against the validated
    snapshot before staging; the commit intent is returned so the caller can
    persist it before committing.
    """
    current = snapshot_repo(repo_path)
    if current.head != expected_head:
        raise SnowError(
            "commit_precondition_failed",
            f"HEAD in {str(repo_path)!r} changed since validation.",
            next_steps=(
                "Re-run validation; Snow does not commit against a moved HEAD.",
            ),
            details={"expected": expected_head, "actual": current.head},
        )
    # Paths are compared without the staged/unstaged status distinction: a
    # retry round after an aborted commit (failed hook, crash between staging
    # and commit) already has exactly the validated paths staged, which flips
    # their porcelain status codes. Content equality is still enforced in
    # execute_commit by the staged-tree comparison against the candidate tree.
    if current.candidate_tree != expected_candidate_tree or sorted(
        c["path"] for c in current.changes
    ) != sorted(c["path"] for c in expected_changes):
        raise SnowError(
            "commit_precondition_failed",
            f"The workspace in {str(repo_path)!r} no longer matches the validated"
            " snapshot.",
            next_steps=(
                "Re-run validation after the workspace settles; Snow only commits"
                " the exact verified state.",
            ),
        )
    intent = {
        "repo": str(repo_path),
        "parent": expected_head,
        "candidate_tree": expected_candidate_tree,
        "changes": expected_changes,
        "label": commit_label,
    }
    return intent


def execute_commit(repo_path: Path, intent: dict[str, Any], message_path: Path) -> dict[str, Any]:
    """Stage the validated paths, verify the staged tree and commit."""
    if not intent["changes"]:
        # Callers handle the no-change path before reaching here, so an empty
        # intent is a contract violation; check before touching the index.
        raise SnowError(
            "commit_precondition_failed",
            "A commit was requested for a repository without validated changes.",
            next_steps=("Snow does not create empty commits.",),
        )
    paths = [change["path"] for change in intent["changes"]]
    run_git(repo_path, "add", "-A", "--", *paths)
    staged_tree = run_git(repo_path, "write-tree").strip()
    if staged_tree != intent["candidate_tree"]:
        raise SnowError(
            "staged_tree_mismatch",
            f"The staged tree in {str(repo_path)!r} differs from the validated"
            " candidate tree.",
            next_steps=(
                "Snow does not commit a tree that was not validated; re-run validation.",
            ),
        )
    run_git(repo_path, "commit", "-F", str(message_path))
    head = run_git(repo_path, "rev-parse", "HEAD").strip()
    tree = run_git(repo_path, "rev-parse", f"{head}^{{tree}}").strip()
    parent = run_git(repo_path, "rev-parse", f"{head}^").strip()
    if parent != intent["parent"] or tree != intent["candidate_tree"]:
        raise SnowError(
            "commit_result_mismatch",
            f"The created commit in {str(repo_path)!r} does not match the validated"
            " object.",
            next_steps=("Check the repository history; Snow did not record this commit.",),
            details={"head": head, "parent": parent, "tree": tree},
        )
    return {"repo": str(repo_path), "parent": parent, "head": head, "tree": tree}


def find_matching_commit(repo_path: Path, parent: str, candidate_tree: str) -> list[str]:
    """Commits in the object graph matching a persisted intent (crash recovery)."""
    log = run_git(repo_path, "log", "--all", "--format=%H %T %P")
    matches = []
    for line in log.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[2] == parent and parts[1] == candidate_tree:
            matches.append(parts[0])
    return matches


def finalize_repo_check(
    repo_path: Path,
    *,
    baseline_head: str,
    recorded_head: str | None,
    recorded_parent: str | None = None,
    candidate_tree: str | None,
) -> None:
    """Verify a finished repo: hash exists, parents/tree/HEAD line up, clean."""
    status = run_git(repo_path, "status", "--porcelain")
    if status.strip():
        raise SnowError(
            "finalize_worktree_dirty",
            f"Repository {str(repo_path)!r} still has uncommitted changes.",
            next_steps=(
                "Inspect the changes; Snow does not clean or commit beyond the"
                " verified paths.",
            ),
        )
    if recorded_head is None:  # no-change completion
        head = run_git(repo_path, "rev-parse", "HEAD").strip()
        if head != baseline_head:
            raise SnowError(
                "finalize_head_moved",
                f"Repository {str(repo_path)!r} was recorded as no-change but HEAD moved.",
                next_steps=("Verify the recorded commit intent before completing.",),
            )
        return
    run_git(repo_path, "cat-file", "-e", f"{recorded_head}^{{commit}}")
    head = run_git(repo_path, "rev-parse", "HEAD").strip()
    if head != recorded_head:
        raise SnowError(
            "finalize_head_mismatch",
            f"HEAD of {str(repo_path)!r} is {head}, expected the recorded commit"
            f" {recorded_head}.",
            next_steps=("Check who moved the branch; Snow does not force it back.",),
        )
    tree = run_git(repo_path, "rev-parse", f"{recorded_head}^{{tree}}").strip()
    parent = run_git(repo_path, "rev-parse", f"{recorded_head}^").strip()
    if candidate_tree and tree != candidate_tree:
        raise SnowError(
            "finalize_tree_mismatch",
            f"The recorded commit tree in {str(repo_path)!r} differs from the"
            " validated candidate tree.",
            next_steps=("Verify the validated snapshot before completing.",),
        )
    if recorded_parent and parent != recorded_parent:
        raise SnowError(
            "finalize_parent_mismatch",
            f"The parent of the recorded commit in {str(repo_path)!r} does not"
            " match the persisted intent.",
            next_steps=("Verify the recorded commit intent before completing.",),
        )
