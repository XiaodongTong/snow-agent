"""Git project boundary for delegated tasks: discovery, preflight, controlled
commits and finalization checks.

All git access goes through explicit argv (never a shell). Snow never runs
reset/clean/stash/push/amend. Changes already present at preflight are
committed by the task's agent in a dedicated round and checked here
(``check_pending_commit``); if they stay uncommitted the task blocks as
``worktree_not_clean``, which the daemon clears once every managed worktree
is clean, and ``task resume`` does too.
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
from .task_store import TaskStore

_GIT_TIMEOUT_S = 60.0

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


def is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    """Whether ``ancestor`` is contained in ``descendant``'s history."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "merge-base", "--is-ancestor", ancestor, descendant],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_S,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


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


# Names skipped only while searching inside an already-ignored directory.
# Delivery itself follows gitignore, not this list.
_SKIP_DIRS = {
    "node_modules", ".venv", "venv", ".tox", ".mypy_cache", ".pytest_cache",
    "build", "dist", "target", "__pycache__",
}
_MAX_DISCOVER_DEPTH = 8
# Guard fingerprint for git repos that sit inside ignored directories.
# Not a delivery baseline: no branch, commit, merge-back, or rollback.
IGNORED_REPO_WATCH = "ignored_repo_watch"


def _rel_to(owner: Path, path: Path) -> str | None:
    try:
        rel = path.resolve().relative_to(owner.resolve())
    except ValueError:
        return None
    text = rel.as_posix()
    if not text or text == ".":
        return None
    return text


def _check_ignore(owner: Path, paths: list[Path]) -> set[Path]:
    """Paths ``git check-ignore`` rejects for ``owner``.

    Covers ``.gitignore``, ``info/exclude`` and the global excludes file,
    including negation. Tracked paths are not ignored.
    """
    mapping: dict[str, Path] = {}
    for path in paths:
        rel = _rel_to(owner, path)
        if rel is not None:
            mapping[rel] = path.resolve()
    if not mapping:
        return set()
    payload = "\0".join(mapping).encode("utf-8", "surrogateescape") + b"\0"
    try:
        proc = subprocess.run(
            ["git", "-C", str(owner), "check-ignore", "-z", "--stdin"],
            input=payload,
            capture_output=True,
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
            "git check-ignore timed out.",
            next_steps=("Check the repository state manually.",),
        ) from err
    if proc.returncode not in (0, 1):
        raise SnowError(
            "git_failed",
            f"git check-ignore failed with exit code {proc.returncode}.",
            next_steps=("Check the repository state manually.",),
            details={"stderr": proc.stderr.decode("utf-8", "replace").strip()[-2000:]},
        )
    ignored: set[Path] = set()
    for raw in proc.stdout.split(b"\0"):
        if not raw:
            continue
        key = raw.decode("utf-8", "surrogateescape").rstrip("/")
        match = mapping.get(key)
        if match is not None:
            ignored.add(match)
    return ignored


def _collect_ignored_repos(directory: Path, found: list[Path], depth: int) -> None:
    """Git repos under an ignored directory. Their contents are not walked."""
    if _has_git_entry(directory):
        found.append(directory.resolve())
        return
    if depth >= _MAX_DISCOVER_DEPTH or directory.name in _SKIP_DIRS:
        return
    try:
        entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
    except OSError:
        return
    for entry in entries:
        if entry.is_symlink() or entry.name == ".git":
            continue
        if not entry.is_dir(follow_symlinks=False):
            continue
        child = Path(entry.path)
        if entry.name in _SKIP_DIRS and not _has_git_entry(child):
            continue
        _collect_ignored_repos(child, found, depth + 1)


def _scan_worktrees(root: Path) -> tuple[list[Path], list[Path]]:
    """Delivery repos, then git repos that only sit inside ignored directories.

    Ignore rules belong to the worktree that owns ``root``. An ignored
    directory is not entered for delivery. A nested repo that is not ignored
    is a delivery repo and is not walked further.
    """
    root = root.resolve()
    owner = _enclosing_worktree(root)
    delivery: list[Path] = []
    ignored: list[Path] = []
    if owner is not None:
        delivery.append(owner)
    if owner is not None and root != owner and root in _check_ignore(owner, [root]):
        _collect_ignored_repos(root, ignored, 0)
        return delivery, ignored
    current: list[tuple[Path, int]] = [(root, 0)]
    while current:
        nxt: list[tuple[Path, int]] = []
        for directory, depth in current:
            if depth >= _MAX_DISCOVER_DEPTH:
                continue
            try:
                entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
            except OSError:
                continue
            children: list[Path] = []
            for entry in entries:
                if entry.is_symlink() or entry.name == ".git":
                    continue
                if not entry.is_dir(follow_symlinks=False):
                    continue
                children.append(Path(entry.path))
            skipped = _check_ignore(owner, children) if owner is not None else set()
            for child in children:
                if child.resolve() in skipped:
                    _collect_ignored_repos(child, ignored, depth + 1)
                    continue
                if _has_git_entry(child):
                    delivery.append(child.resolve())
                    continue
                nxt.append((child, depth + 1))
        current = nxt
    return delivery, ignored


def discover_repos(root: Path) -> list[RepoInfo]:
    """Find delivery repos for ``root``.

    The owning worktree is included. Nested repos are included only when
    that worktree does not ignore them. Symbolic links are not followed.
    A gitlink in a discovered repo is rejected.
    """
    root = root.resolve()
    if not root.is_dir():
        raise SnowError(
            "invalid_cwd",
            f"The project directory {str(root)!r} does not exist or is not a directory.",
            next_steps=("Check the --cwd path on the execution host.",),
        )
    repo_dirs, _ignored = _scan_worktrees(root)
    if not repo_dirs:
        raise SnowError(
            "project_not_git",
            f"No git repository was found under {str(root)!r}.",
            next_steps=(
                "Delegated coding tasks need a git repository so Snow can"
                " record baselines and create verified commits.",
            ),
        )
    repos: list[RepoInfo] = []
    for repo_dir in sorted(set(repo_dirs), key=lambda p: str(p)):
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
                    "Delegation does not orchestrate parent/child gitlink"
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


def named_branch(repo: Path) -> str | None:
    """The branch checked out at ``repo``, or None when HEAD is detached.

    Reads the symbolic ref. A caller-supplied branch name is not accepted.
    """
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "symbolic-ref", "--quiet", "HEAD"],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_S,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    ref = proc.stdout.strip()
    prefix = "refs/heads/"
    if not ref.startswith(prefix):
        return None
    name = ref[len(prefix):]
    return name or None


def ignored_repo_fingerprint(root: Path) -> list[dict[str, str]]:
    """State of git repos that live only inside ignored directories.

    Not a delivery baseline. Callers store it to notice a later change and
    then refuse to branch, commit, or roll those repos back.
    """
    _delivery, ignored = _scan_worktrees(root.resolve())
    items: list[dict[str, str]] = []
    for path in ignored:
        try:
            head = run_git(path, "rev-parse", "HEAD").strip()
        except SnowError:
            head = ""
        status = run_git(
            path,
            "-c",
            "core.quotepath=false",
            "status",
            "--porcelain",
            "-z",
            "--untracked-files=all",
        )
        items.append({
            "path": str(path),
            "head": head,
            "branch": named_branch(path) or "",
            "status_sha256": hashlib.sha256(status.encode()).hexdigest(),
        })
    items.sort(key=lambda item: item["path"])
    return items


def list_worktrees(repo: Path) -> list[dict[str, str]]:
    """Porcelain worktree list. ``branch`` is omitted when HEAD is detached."""
    raw = run_git(repo, "worktree", "list", "--porcelain")
    items: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in raw.splitlines():
        if not line:
            if current.get("path"):
                items.append(current)
            current = {}
            continue
        if line.startswith("worktree "):
            current["path"] = line[len("worktree "):]
        elif line.startswith("branch "):
            current["branch"] = line[len("branch "):]
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD "):]
    if current.get("path"):
        items.append(current)
    return items


def _enclosing_worktree(path: Path) -> Path | None:
    """Nearest worktree root at ``path`` or above it, without following links."""
    current = path.resolve()
    for candidate in (current, *current.parents):
        if _has_git_entry(candidate):
            return candidate
        if candidate.parent == candidate:
            break
    return None


def _resolve_git_path(repo: Path, raw: str) -> Path:
    """Resolve a git path against ``repo``, never the process cwd.

    ``git rev-parse --git-common-dir`` often prints a relative path such as
    ``.git``. ``Path.resolve()`` would then use the worker cwd (daemon workers
    often start at ``/``), collapsing every ordinary repo to ``/.git``.
    """
    path = Path(raw)
    if not path.is_absolute():
        path = repo / path
    return path.resolve()


def repo_identity(repo: Path) -> tuple[str, str]:
    """Return ``(git_dir, common_dir)``; aliased worktrees share identity."""
    repo = repo.resolve()
    git_dir = Path(run_git(repo, "rev-parse", "--absolute-git-dir").strip()).resolve()
    common_raw = run_git(repo, "rev-parse", "--git-common-dir").strip()
    common_dir = _resolve_git_path(repo, common_raw)
    return str(git_dir), str(common_dir)


def heal_common_dir(repo: dict[str, Any]) -> dict[str, Any]:
    """Correct a frozen ``common_dir`` mis-resolved against the process cwd.

    Safe only when live ``git_dir`` still matches the stored value (the 0.2.2
    relative-path bug). Real identity drift is left unchanged for callers to
    reject.
    """
    git_dir, common_dir = repo_identity(Path(repo["repo_path"]))
    if git_dir != repo["git_dir"] or common_dir == repo["common_dir"]:
        return repo
    updated = dict(repo)
    updated["common_dir"] = common_dir
    return updated


def _parse_porcelain(raw: str) -> list[dict[str, str]]:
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


def _nested_git_prefixes(repo: Path, changes: list[dict[str, str]]) -> list[str]:
    """Relative paths of nested git repos that appear in ``changes``."""
    prefixes: list[str] = []
    seen: set[str] = set()
    for change in changes:
        rel = change["path"].strip().rstrip("/")
        if not rel:
            continue
        cursor = Path()
        for part in Path(rel).parts:
            cursor = cursor / part
            key = cursor.as_posix()
            if (repo / cursor / ".git").exists():
                if key not in seen:
                    seen.add(key)
                    prefixes.append(key)
                break
    return prefixes


def _outside_nested_git(
    changes: list[dict[str, str]], prefixes: list[str]
) -> list[dict[str, str]]:
    if not prefixes:
        return changes
    kept: list[dict[str, str]] = []
    for change in changes:
        rel = change["path"].strip().rstrip("/")
        if any(rel == prefix or rel.startswith(prefix + "/") for prefix in prefixes):
            continue
        kept.append(change)
    return kept


def _workspace_changes(repo_path: Path) -> tuple[list[dict[str, str]], list[str]]:
    raw = run_git(
        repo_path,
        "-c",
        "core.quotepath=false",
        "status",
        "--porcelain",
        "-z",
        "--untracked-files=all",
    )
    parsed = _parse_porcelain(raw)
    prefixes = _nested_git_prefixes(repo_path, parsed)
    return _outside_nested_git(parsed, prefixes), prefixes


def uncommitted_status(repo_path: Path) -> str:
    """Porcelain status of one repository. Read-only: never reset, clean, or stash.

    A nested git repo is not this repo's content: ``git add`` would record it
    as a gitlink, and an ignored checkout does not appear here at all.
    """
    changes, _prefixes = _workspace_changes(repo_path)
    return "\n".join(f"{change['status']} {change['path']}" for change in changes)


def dirty_worktrees(root: Path) -> list[dict[str, str]]:
    """Repositories under ``root`` that still have uncommitted changes.

    Read-only. Used to decide whether a ``worktree_not_clean`` preflight block
    has cleared. Does not reset, clean, stash, or otherwise modify the workspace.
    """
    dirty: list[dict[str, str]] = []
    for repo in discover_repos(root):
        status = uncommitted_status(Path(repo.repo_path))
        if status:
            dirty.append({"repo": repo.repo_path, "status": status[-2000:]})
    return dirty


def check_git_operation(repo: RepoInfo) -> None:
    """Reject a repository with an unfinished merge/rebase/cherry-pick/... ."""
    git_dir = Path(repo.git_dir)
    for marker in _IN_PROGRESS_MARKERS:
        if (git_dir / marker).exists():
            raise SnowError(
                "git_operation_in_progress",
                f"Repository {repo.repo_path!r} has an unfinished git operation"
                f" ({marker}).",
                next_steps=("Finish or abort the operation, then resume the task.",),
            )


def check_pending_commit(
    repo_path: Path,
    *,
    baseline_head: str,
    baseline_branch: str | None,
    candidate_tree: str,
) -> dict[str, Any]:
    """Check that the pre-existing changes were committed as they were.

    Read-only. The agent asked to commit the changes it found at preflight
    must leave the branch in place, only add commits on top of the baseline
    (no reset, rebase or amend), and the resulting HEAD tree must equal the
    candidate tree recorded before the round (nothing discarded, nothing
    added). Returns ``{"repo", "parent", "head"}`` or raises a SnowError with
    code ``pending_commit_mismatch``.
    """
    head = run_git(repo_path, "rev-parse", "HEAD").strip()
    problems: list[str] = []
    branch = _current_branch(repo_path)
    if baseline_branch and branch != baseline_branch:
        problems.append(f"branch changed from {baseline_branch!r} to {branch!r}")
    if head != baseline_head:
        ancestor = subprocess.run(
            ["git", "-C", str(repo_path), "merge-base", "--is-ancestor", baseline_head, head],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_S,
        )
        if ancestor.returncode != 0:
            problems.append("HEAD no longer descends from the preflight baseline")
    tree = run_git(repo_path, "rev-parse", f"{head}^{{tree}}").strip()
    if tree != candidate_tree:
        problems.append(
            "the committed content differs from the changes found at preflight"
        )
    if problems:
        raise SnowError(
            "pending_commit_mismatch",
            f"Repository {str(repo_path)!r} was not committed as found: "
            + "; ".join(problems) + ".",
            next_steps=(
                "Inspect the repository history and content; Snow does not reset"
                " or rewrite it. After restoring what you want, run"
                " 'snow-agent task resume TASK_ID'.",
            ),
            details={"repo": str(repo_path), "baseline_head": baseline_head, "head": head},
        )
    return {"repo": str(repo_path), "parent": baseline_head, "head": head}


def status_changes(repo_path: Path) -> list[dict[str, str]]:
    """Parse ``git status`` into change records, NUL-safe.

    Uses ``-z`` with ``core.quotepath=false`` so renamed and non-ASCII paths
    survive verbatim; a rename contributes both its old and new path.
    Nested git repos are omitted so the parent does not absorb them.
    """
    changes, _prefixes = _workspace_changes(repo_path)
    return changes


@dataclass
class RepoSnapshot:
    """Frozen workspace state used as the implementation acceptance and commit object."""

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
    changes, prefixes = _workspace_changes(repo_path)
    with tempfile.TemporaryDirectory(prefix="snow-idx-") as tmp:
        index = Path(tmp) / "idx"
        env = {"GIT_INDEX_FILE": str(index)}
        run_git(repo_path, "read-tree", "HEAD", env_extra=env)
        add_args = ["add", "-A", "--", "."]
        for prefix in prefixes:
            add_args.append(f":(exclude){prefix}")
        run_git(repo_path, *add_args, env_extra=env)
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


def controlled_commit(
    repo_path: Path,
    *,
    expected_head: str,
    expected_candidate_tree: str,
    expected_changes: list[dict[str, str]],
    message_path: Path,
    commit_label: str,
) -> dict[str, Any]:
    """Stage exactly the accepted paths and create one plain commit.

    Checks HEAD, candidate tree and change list against the accepted
    snapshot before staging; the commit intent is returned so the caller can
    persist it before committing.
    """
    current = snapshot_repo(repo_path)
    if current.head != expected_head:
        raise SnowError(
            "commit_precondition_failed",
            f"HEAD in {str(repo_path)!r} changed since implementation acceptance.",
            next_steps=(
                "Inspect and restore the accepted HEAD before retrying this report.",
            ),
            details={"expected": expected_head, "actual": current.head},
        )
    # Paths are compared without the staged/unstaged status distinction: a
    # retry round after an aborted commit (failed hook, crash between staging
    # and commit) already has exactly the accepted paths staged, which flips
    # their porcelain status codes. Content equality is still enforced in
    # execute_commit by the staged-tree comparison against the candidate tree.
    if current.candidate_tree != expected_candidate_tree or sorted(
        c["path"] for c in current.changes
    ) != sorted(c["path"] for c in expected_changes):
        raise SnowError(
            "commit_precondition_failed",
            f"The workspace in {str(repo_path)!r} no longer matches the accepted"
            " snapshot.",
            next_steps=(
                "Restore the accepted workspace contents before retrying the commit report;"
                " use task show to inspect the task state.",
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
    """Stage the accepted paths, verify the staged tree and commit."""
    if not intent["changes"]:
        # Callers handle the no-change path before reaching here, so an empty
        # intent is a contract violation; check before touching the index.
        raise SnowError(
            "commit_precondition_failed",
            "A commit was requested for a repository without accepted changes.",
            next_steps=("Snow does not create empty commits.",),
        )
    indexed = set(run_git(repo_path, "ls-files", "-z").split("\0"))
    # A staged rename/deletion has already removed its old path from the
    # index. Passing that missing path to git add would fail, although its
    # deletion is already staged and belongs to the accepted candidate tree.
    paths = [
        change["path"] for change in intent["changes"]
        if change["path"] in indexed or (repo_path / change["path"]).exists()
        or (repo_path / change["path"]).is_symlink()
    ]
    if paths:
        run_git(repo_path, "add", "-A", "--", *paths)
    staged_tree = run_git(repo_path, "write-tree").strip()
    if staged_tree != intent["candidate_tree"]:
        raise SnowError(
            "staged_tree_mismatch",
            f"The staged tree in {str(repo_path)!r} differs from the accepted"
            " candidate tree.",
            next_steps=(
                "Snow does not commit a tree that was not accepted;"
                " submit a new implementation report.",
            ),
        )
    run_git(repo_path, "commit", "-F", str(message_path))
    head = run_git(repo_path, "rev-parse", "HEAD").strip()
    tree = run_git(repo_path, "rev-parse", f"{head}^{{tree}}").strip()
    parent = run_git(repo_path, "rev-parse", f"{head}^").strip()
    if parent != intent["parent"] or tree != intent["candidate_tree"]:
        raise SnowError(
            "commit_result_mismatch",
            f"The created commit in {str(repo_path)!r} does not match the accepted"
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
    status = uncommitted_status(repo_path)
    if status:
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
            " accepted candidate tree.",
            next_steps=("Verify the accepted snapshot before completing.",),
        )
    if recorded_parent and parent != recorded_parent:
        raise SnowError(
            "finalize_parent_mismatch",
            f"The parent of the recorded commit in {str(repo_path)!r} does not"
            " match the persisted intent.",
            next_steps=("Verify the recorded commit intent before completing.",),
        )


def recover_commit_intents(store: TaskStore, task_id: str) -> list[dict[str, Any]]:
    """Match persisted commit intents against actual git (crash recovery).

    A unique object-graph match is accepted even if the branch has moved on;
    finalization re-verifies HEAD and blocks on any discrepancy.
    """
    matched: list[dict[str, Any]] = []
    for step in store.steps_for(task_id, kind="commit_intent"):
        intent = step["detail"]
        if any(
            done["detail"]["repo"] == intent["repo"]
            for done in store.steps_for(task_id, kind="commit_done")
        ):
            continue  # already recorded; never double-record
        try:
            heads = find_matching_commit(
                Path(intent["repo"]), intent["parent"], intent["candidate_tree"]
            )
        except SnowError:
            continue
        if len(heads) == 1:
            matched.append(
                {
                    "repo": intent["repo"],
                    "parent": intent["parent"],
                    "head": heads[0],
                    "candidate_tree": intent["candidate_tree"],
                }
            )
    return matched
