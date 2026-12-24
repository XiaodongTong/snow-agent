"""Keep unfinished coding work outside the checkout while a failed task waits."""

from __future__ import annotations

import hashlib
import tempfile
from pathlib import Path
from typing import Any

from . import task_git
from .errors import SnowError
from .task_store import TaskStore

_git = task_git.run_git


def pending(store: TaskStore, task_id: str) -> dict[str, Any] | None:
    saved = store.latest_step(task_id, "work_saved")
    if not saved:
        return None
    restored = store.latest_step(task_id, "work_restored")
    if restored and restored["id"] > saved["id"]:
        return None
    return saved["detail"]


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
        return digest.hexdigest()


def _verify_repo(repo: Path, frozen: dict[str, Any]) -> str:
    if task_git.repo_identity(repo) != (frozen["git_dir"], frozen["common_dir"]):
        raise SnowError("repository_set_changed", "The execution checkout changed.")
    if _git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip() != frozen["baseline_branch"]:
        raise SnowError("commit_precondition_failed", "The execution branch changed.")
    task_git.check_git_operation(task_git.RepoInfo(
        repo_path=str(repo), git_dir=frozen["git_dir"], common_dir=frozen["common_dir"],
        baseline_head=frozen["baseline_head"], baseline_branch=frozen["baseline_branch"],
    ))
    head = _git(repo, "rev-parse", "HEAD").strip()
    if not task_git.is_ancestor(repo, frozen["baseline_head"], head):
        raise SnowError("baseline_drift", "The execution branch left its baseline.")
    return head


def _apply(parts: list[tuple[Path, Path, bool]], *, reverse: bool) -> None:
    # Check the whole set before touching any repo. The worktree and index
    # patches are independent, both relative to HEAD. No reset or clean.
    for check in (True, False):
        for repo, path, cached in parts:
            args = ["apply", "--binary", "--whitespace=nowarn"]
            if cached:
                args.append("--cached")
            if reverse:
                args.append("--reverse")
            if check:
                args.append("--check")
            _git(repo, *args, str(path))


def save(store: TaskStore, task: dict[str, Any]) -> None:
    """Called only under the worker locks, after all agent writers stopped."""
    task_id = task["task_id"]
    if task["stage"] not in ("implement", "commit") or pending(store, task_id):
        return
    accepted = store.latest_step(task_id, "implementation_accepted")
    snapshots = {
        s["repo_path"]: s for s in accepted["detail"]["snapshots"]
    } if accepted and task["stage"] == "commit" else {}
    done = {s["detail"]["repo"] for s in store.steps_for(task_id, kind="commit_done")}
    parts = []
    records = []
    for frozen in store.repos_for(task_id):
        repo = Path(frozen["repo_path"])
        if str(repo) in done or not task_git.uncommitted_status(repo):
            continue
        head = _verify_repo(repo, frozen)
        if head != frozen["baseline_head"]:
            raise SnowError("baseline_drift", "The checkout advanced during execution.")
        snapshot = task_git.snapshot_repo(repo)
        paths = []
        if snapshots:
            # After acceptance the worker only owns the approved paths. Keep
            # later, unrelated edits (including staged ones) in the checkout.
            approved = snapshots.get(str(repo))
            if not approved or not approved["changes"]:
                continue
            paths = [f":(literal){change['path']}" for change in approved["changes"]]
            if _git(repo, "diff", "--name-only", approved["candidate_tree"],
                    snapshot.candidate_tree, "--", *paths):
                raise SnowError("commit_precondition_failed", "Accepted files changed.")
        index = _git(repo, "write-tree").strip()
        # Save both trees, including untracked files, staged deletions and
        # partially staged edits. Git writes binary data directly to disk.
        for cached, tree in ((False, snapshot.candidate_tree), (True, index)):
            with tempfile.NamedTemporaryFile(
                dir=store.products_dir(task_id), suffix=".patch", delete=False
            ) as file:
                path = Path(file.name)
            _git(
                repo, "diff", "--binary", "--no-renames", "--no-ext-diff", "--no-textconv",
                "--src-prefix=a/", "--dst-prefix=b/", f"--output={path}", head, tree, "--", *paths,
            )
            if not path.stat().st_size:
                path.unlink()
                continue
            parts.append((repo, path, cached))
            records.append({
                "repo": str(repo), "head": head, "file": path.name,
                "cached": cached, "sha256": _digest(path),
            })
    if not parts:
        return
    # Persist the recovery data before changing the checkout, even on a crash.
    store.add_step(task_id, task["stage"], "work_saved", {"patches": records})
    _apply(parts, reverse=True)


def restore(store: TaskStore, task: dict[str, Any]) -> None:
    """Reapply saved changes after claiming the task, never over local edits."""
    task_id = task["task_id"]
    saved = pending(store, task_id)
    if not saved:
        return
    frozen = {r["repo_path"]: r for r in store.repos_for(task_id)}
    parts = []
    heads = {}
    advanced = False
    for record in saved["patches"]:
        repo = Path(record["repo"])
        if repo not in heads:
            heads[repo] = _verify_repo(repo, frozen[str(repo)])
            if task_git.uncommitted_status(repo):
                raise SnowError("restore_conflict", f"Local edits in {repo} prevent recovery.")
        advanced |= heads[repo] != record["head"]
        path = store.products_dir(task_id) / record["file"]
        if _digest(path) != record["sha256"]:
            raise SnowError("restore_conflict", "The saved changes have been modified.")
        parts.append((repo, path, record["cached"]))
    _apply(parts, reverse=False)
    if advanced:
        # A different HEAD requires a new accepted report before committing.
        for repo, head in heads.items():
            frozen[str(repo)]["baseline_head"] = head
        store.freeze_repos(task_id, list(frozen.values()))
        accepted = store.latest_step(task_id, "implementation_accepted")
        if accepted:
            store.add_step(task_id, "implement", "recheck_implementation", {})
        store.set_stage(task_id, "implement")
    store.add_step(task_id, task["stage"], "work_restored", {"advanced": advanced})
