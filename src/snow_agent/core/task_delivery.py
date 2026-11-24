"""Delivery branch binding and merge-back for coding tasks.

The branch is read from a worktree checkout at submit time and then frozen.
A later checkout switch does not retarget a queued task. Snow merges the
verified commits onto that branch only after the agent can no longer write,
and the task stays incomplete until every bound branch passes.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import task_git
from .errors import SnowError
from .task_policy import is_free_workflow
from .task_store import TaskStore

_VERIFY_HINT = (
    "Pass --deliver-from PATH, where PATH is the workspace checked out on the"
    " branch that should receive the commits. Snow reads that checkout. A branch"
    " name, shared commit history, or worktree location does not identify it."
)


def resolve_targets(cwd: str, deliver_from: str | None) -> list[dict[str, Any]]:
    """Read one delivery branch per repository under ``cwd``.

    ``deliver_from`` is the original workspace when ``cwd`` is an isolation
    directory. Without it, the checkout at ``cwd`` itself is the source.
    ``project_not_git`` propagates so a non-repository coding task still queues
    and fails in the worker the way it always has. Every other gap is reported
    here, before an agent starts.
    """
    execution = task_git.discover_repos(Path(cwd))
    if deliver_from:
        try:
            origin_root = Path(deliver_from)
            origin = task_git.discover_repos(origin_root)
        except SnowError as err:
            if err.code == "project_not_git":
                raise SnowError(
                    "delivery_target_unverified",
                    f"{deliver_from!r} is not inside a git worktree, so Snow cannot"
                    " read a delivery branch from it.",
                    next_steps=(_VERIFY_HINT,),
                    details={"deliver_from": deliver_from},
                ) from err
            raise
        source = "deliver_from"
    else:
        origin = execution
        source = "cwd"
    origin_by_common: dict[str, task_git.RepoInfo] = {}
    for repo in origin:
        previous = origin_by_common.get(repo.common_dir)
        if previous is not None and previous.baseline_branch != repo.baseline_branch:
            raise SnowError(
                "delivery_target_unverified",
                f"Repository {repo.common_dir!r} is checked out on more than one"
                " branch under the delivery workspace, so the target is not unique.",
                next_steps=(_VERIFY_HINT,),
                details={"common_dir": repo.common_dir},
            )
        origin_by_common.setdefault(repo.common_dir, repo)
    missing: list[dict[str, str]] = []
    targets: list[dict[str, Any]] = []
    for repo in execution:
        match = origin_by_common.get(repo.common_dir)
        if match is None:
            missing.append({
                "repo": repo.repo_path,
                "reason": "no checkout of this repository under the delivery workspace",
            })
            continue
        branch = task_git.named_branch(Path(match.repo_path))
        if not branch:
            missing.append({
                "repo": match.repo_path,
                "reason": "detached HEAD; the checkout has no named branch",
            })
            continue
        tip = task_git.run_git(Path(match.repo_path), "rev-parse", "HEAD").strip()
        targets.append({
            "common_dir": repo.common_dir,
            "branch": branch,
            "source_path": match.repo_path,
            "repo_path": repo.repo_path,
            "bound_head": tip,
            "source": source,
        })
    if missing:
        shown = ", ".join(item["repo"] for item in missing[:5])
        raise SnowError(
            "delivery_target_unverified",
            "Snow cannot determine a delivery branch before starting an agent: "
            + shown + ".",
            next_steps=(_VERIFY_HINT,),
            details={"missing": missing, "cwd": str(Path(cwd).resolve())},
        )
    return targets


def enforce_ignored_repo_bounds(store: TaskStore, task: dict[str, Any]) -> None:
    """Fail when an ignored git repo changed after the task was bound.

    The first call records a fingerprint. Later calls compare it. The
    fingerprint is not a delivery baseline: Snow does not bind a branch,
    commit, merge, or roll these repositories back.
    """
    if is_free_workflow(task.get("workflow")):
        return
    current = task_git.ignored_repo_fingerprint(Path(task["project_key"]))
    steps = store.steps_for(task["task_id"], kind=task_git.IGNORED_REPO_WATCH)
    if not steps:
        store.add_step(
            task["task_id"],
            task.get("stage") or "preflight",
            task_git.IGNORED_REPO_WATCH,
            {"repos": current},
        )
        return
    recorded = steps[0]["detail"].get("repos") or []
    if recorded == current:
        return
    left = {item["path"]: item for item in recorded}
    right = {item["path"]: item for item in current}
    changed = [
        path for path in sorted(set(left) | set(right)) if left.get(path) != right.get(path)
    ]
    shown = ", ".join(changed[:5])
    raise SnowError(
        "changes_out_of_bounds",
        "The task changed a Git repository outside delivery ("
        + shown
        + "). It is ignored by the owning repository, so Snow did not create"
        " a branch, commit, or roll it back.",
        next_steps=(
            "Leave that repository as you want it; Snow will not commit or"
            " restore it. To deliver it, submit with --cwd pointed at that"
            " repository.",
        ),
        details={"repos": changed},
    )


def require_bound(store: TaskStore, task: dict[str, Any]) -> None:
    """Block coding work that has no frozen delivery branch.

    In-progress tasks created before delivery binding have no reliable original
    branch. They do not continue into preflight or commit until one is supplied.
    """
    if is_free_workflow(task.get("workflow")):
        return
    if store.delivery_targets(task["task_id"]):
        enforce_ignored_repo_bounds(store, task)
        return
    raise SnowError(
        "delivery_target_required",
        f"Task {task['task_id']} has no verified delivery branch. Snow will not"
        " start or continue delivery until the original workspace is named.",
        next_steps=(
            _VERIFY_HINT,
            "snow-agent task resume "
            f"{task['task_id']} --deliver-from PATH",
        ),
        details={"task_id": task["task_id"], "project": task["project_key"]},
    )


def bind_existing(
    store: TaskStore, task: dict[str, Any], deliver_from: str
) -> list[dict[str, Any]]:
    """Attach a verified target to a task that does not have one yet."""
    if is_free_workflow(task.get("workflow")):
        raise SnowError(
            "invalid_arguments",
            "A free delegation does not merge commits onto a delivery branch.",
            next_steps=("Resume the free task without --deliver-from.",),
        )
    resolved = resolve_targets(task["project_key"], deliver_from)
    current = store.delivery_targets(task["task_id"])
    if current:
        if not _same_binding(current, resolved):
            raise SnowError(
                "delivery_target_conflict",
                f"Task {task['task_id']} is already bound to a different delivery"
                " branch.",
                next_steps=(
                    "Use task show to read the bound branch. Snow does not"
                    " retarget a task that already has one.",
                ),
                details={"bound": _public_targets(current, [], None, None)},
            )
        return current
    store.replace_delivery_targets(task["task_id"], resolved)
    _ensure_legacy_base(store, task["task_id"], resolved)
    return resolved


def catch_up(
    store: TaskStore, task: dict[str, Any], repos: list[task_git.RepoInfo]
) -> list[task_git.RepoInfo]:
    """Move an isolation checkout onto the commits already delivered.

    Direct execution on the delivery branch is left untouched. A clean
    isolation branch that is behind fast-forwards. A branch that already has
    this task's preflight commits merges the delivery tip in. The recorded
    base is the delivery tip after that sync; the returned repos carry the
    execution HEAD that preflight then freezes.
    """
    require_bound(store, task)
    targets = {item["common_dir"]: item for item in store.delivery_targets(task["task_id"])}
    updated: list[task_git.RepoInfo] = []
    for repo in repos:
        target = targets.get(repo.common_dir)
        if target is None:
            raise SnowError(
                "delivery_target_required",
                f"Repository {repo.repo_path!r} has no delivery branch on task"
                f" {task['task_id']}.",
                next_steps=(_VERIFY_HINT,),
                details={"repo": repo.repo_path},
            )
        repo_path = Path(repo.repo_path)
        tip = _branch_tip(repo_path, target["branch"])
        head = _sync_execution(repo_path, target["branch"], tip)
        store.add_step(task["task_id"], "preflight", "delivery_base", {
            "common_dir": repo.common_dir,
            "branch": target["branch"],
            "source_path": target["source_path"],
            "repo": repo.repo_path,
            "head": tip,
        })
        updated.append(task_git.RepoInfo(
            repo_path=repo.repo_path,
            git_dir=repo.git_dir,
            common_dir=repo.common_dir,
            baseline_head=head,
            baseline_branch=task_git.named_branch(repo_path) or repo.baseline_branch,
        ))
    return updated


def land(store: TaskStore, task: dict[str, Any]) -> list[dict[str, Any]]:
    """Fast-forward each delivery branch to this task's verified HEAD.

    Already-landed repositories are reused, including a fast-forward that
    reached the branch before its step was recorded. The branch is not moved
    when it has foreign commits or the checkout that holds it is dirty.
    """
    require_bound(store, task)
    _assert_agent_stopped(store, task)
    targets = {item["common_dir"]: item for item in store.delivery_targets(task["task_id"])}
    landed = _landed(store, task["task_id"])
    bases = _bases(store, task["task_id"])
    recorded: list[dict[str, Any]] = []
    for repo in store.repos_for(task["task_id"]):
        target = targets.get(repo["common_dir"])
        if target is None:
            raise SnowError(
                "delivery_target_required",
                f"Repository {repo['repo_path']!r} has no delivery branch.",
                next_steps=(_VERIFY_HINT,),
                details={"repo": repo["repo_path"]},
            )
        repo_path = Path(repo["repo_path"])
        expected = _execution_head(store, task["task_id"], repo)
        base = bases.get(repo["common_dir"], repo["baseline_head"])
        tip = _branch_tip(repo_path, target["branch"])
        previous = landed.get(repo["common_dir"])
        if previous and (
            tip == previous.get("head") or task_git.is_ancestor(repo_path, previous["head"], tip)
        ):
            recorded.append(previous)
            continue
        if tip == expected:
            recorded.append(_record_land(
                store, task["task_id"], repo, target, expected, base, no_change=expected == base,
            ))
            continue
        if not task_git.is_ancestor(repo_path, base, expected):
            raise _blocked(
                "delivery_missing",
                f"The verified commits in {repo['repo_path']!r} do not contain the"
                f" delivery base {base[:12]}.",
                repo, target, expected, tip,
            )
        if tip != base:
            code = (
                "delivery_advanced"
                if task_git.is_ancestor(repo_path, base, tip)
                else "delivery_diverged"
            )
            raise _blocked(
                code,
                f"Branch {target['branch']!r} of {repo['repo_path']!r} moved from"
                f" {base[:12]} to {tip[:12]} before merge-back. The verified"
                f" commits at {expected[:12]} are unchanged.",
                repo, target, expected, tip,
            )
        _fast_forward(repo_path, target, expected, base)
        recorded.append(_record_land(
            store, task["task_id"], repo, target, expected, base, no_change=expected == base,
        ))
    return recorded


def stop_refusal(store: TaskStore, task: dict[str, Any]) -> dict[str, Any] | None:
    """Refuse a queue-releasing stop once any repository has landed.

    Nothing has landed: cancel, pause and delete proceed. A partial or complete
    merge-back stays on the branch, and the task keeps the queue until every
    repository is verified.
    """
    if is_free_workflow(task.get("workflow")):
        return None
    targets = store.delivery_targets(task["task_id"])
    if not targets:
        return None
    landed = _landed(store, task["task_id"])
    if not landed:
        return None
    pending = [item["branch"] for item in targets if item["common_dir"] not in landed]
    if pending:
        message = (
            "Some repositories already landed on their delivery branches"
            f" ({', '.join(sorted(landed))}). Branches still waiting:"
            f" {', '.join(pending)}. Landed commits stay; resume finishes the rest."
        )
    else:
        message = (
            "Every delivery branch already contains this task's commits. Resume"
            " so Snow can finish verification. The landed commits stay."
        )
    return {
        "message": message,
        "landed": sorted(landed),
        "pending": pending,
    }


def public_targets(
    store: TaskStore,
    task: dict[str, Any],
) -> list[dict[str, Any]]:
    targets = store.delivery_targets(task["task_id"])
    steps = store.steps_for(task["task_id"])
    reason = task.get("blocked_reason")
    detail = _decode_detail(task.get("blocked_detail"))
    return _public_targets(targets, steps, reason, detail)


def public_from_rows(
    targets: list[dict[str, Any]] | None,
    steps: list[dict[str, Any]] | None,
    task: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    reason = (task or {}).get("blocked_reason")
    detail = _decode_detail((task or {}).get("blocked_detail"))
    return _public_targets(targets or [], steps or [], reason, detail)


def _public_targets(
    targets: list[dict[str, Any]],
    steps: list[dict[str, Any]],
    reason: str | None,
    detail: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    landed = {}
    for step in steps:
        if step.get("kind") != "delivery_landed":
            continue
        body = _step_detail(step)
        common = body.get("common_dir")
        if common:
            landed[common] = body
    pending_reason = None
    if reason and str(reason).startswith("delivery_"):
        pending_reason = (detail or {}).get("message") or reason
    view = []
    for target in targets:
        land_row = landed.get(target["common_dir"])
        item: dict[str, Any] = {
            "branch": target["branch"],
            "source": target["source_path"],
            "repo": target.get("repo_path") or target.get("repo"),
            "landed_head": land_row.get("head") if land_row else None,
        }
        if land_row and land_row.get("no_change"):
            item["no_change"] = True
        if pending_reason and not land_row:
            item["pending_reason"] = pending_reason
        view.append(item)
    return view


def _same_binding(current: list[dict[str, Any]], resolved: list[dict[str, Any]]) -> bool:
    left = {(item["common_dir"], item["branch"]) for item in current}
    right = {(item["common_dir"], item["branch"]) for item in resolved}
    return left == right


def _ensure_legacy_base(
    store: TaskStore, task_id: str, targets: list[dict[str, Any]]
) -> None:
    """Record a base for a task that already froze repositories before binding."""
    if _bases(store, task_id):
        return
    by_common = {item["common_dir"]: item for item in targets}
    for repo in store.repos_for(task_id):
        target = by_common.get(repo["common_dir"])
        if target is None:
            continue
        repo_path = Path(repo["repo_path"])
        try:
            tip = _branch_tip(repo_path, target["branch"])
            head = task_git.run_git(repo_path, "rev-parse", "HEAD").strip()
        except SnowError:
            continue
        if tip != head and not task_git.is_ancestor(repo_path, tip, head):
            continue
        store.add_step(task_id, "preflight", "delivery_base", {
            "common_dir": repo["common_dir"],
            "branch": target["branch"],
            "source_path": target["source_path"],
            "repo": repo["repo_path"],
            "head": tip,
        })


def _sync_execution(repo: Path, branch: str, tip: str) -> str:
    head = task_git.run_git(repo, "rev-parse", "HEAD").strip()
    if head == tip or task_git.is_ancestor(repo, tip, head):
        return head
    status = task_git.uncommitted_status(repo)
    if status:
        raise SnowError(
            "delivery_catchup_failed",
            f"Isolation checkout {str(repo)!r} is behind {branch!r} and has"
            " uncommitted changes, so Snow did not update it.",
            next_steps=(
                "Commit or remove those changes, then resume. Snow does not"
                " reset, clean, or stash them.",
            ),
            details={"repo": str(repo), "branch": branch, "status": status[-2000:]},
        )
    if task_git.is_ancestor(repo, head, tip):
        task_git.run_git(repo, "merge", "--ff-only", tip)
        return task_git.run_git(repo, "rev-parse", "HEAD").strip()
    try:
        task_git.run_git(repo, "merge", "--no-edit", tip)
    except SnowError as err:
        try:
            task_git.run_git(repo, "merge", "--abort")
        except SnowError:
            pass
        raise SnowError(
            "delivery_catchup_failed",
            f"Isolation checkout {str(repo)!r} could not take the commits already"
            f" on {branch!r}.",
            next_steps=(
                "Resolve the branch history so the isolation checkout can contain"
                " the delivery tip, then resume. Snow did not reset either side.",
            ),
            details={"repo": str(repo), "branch": branch, "message": err.message},
        ) from err
    return task_git.run_git(repo, "rev-parse", "HEAD").strip()


def _fast_forward(
    repo: Path, target: dict[str, Any], expected: str, base: str
) -> None:
    branch = target["branch"]
    ref = f"refs/heads/{branch}"
    checkout = None
    for item in task_git.list_worktrees(repo):
        if item.get("branch") == ref:
            checkout = Path(item["path"])
            break
    if checkout is not None:
        status = task_git.uncommitted_status(checkout)
        if status:
            raise _blocked(
                "delivery_worktree_dirty",
                f"Branch {branch!r} is checked out at {str(checkout)!r} with"
                " uncommitted changes. Snow did not merge and did not touch"
                " either side.",
                {"repo_path": str(repo), "common_dir": target["common_dir"]},
                target,
                expected,
                base,
                extra={"worktree": str(checkout), "status": status[-2000:]},
            )
        task_git.run_git(checkout, "merge", "--ff-only", expected)
    else:
        try:
            task_git.run_git(repo, "update-ref", ref, expected, base)
        except SnowError as err:
            raise _blocked(
                "delivery_advanced",
                f"Branch {branch!r} changed while Snow was merging"
                f" {expected[:12]}.",
                {"repo_path": str(repo), "common_dir": target["common_dir"]},
                target,
                expected,
                base,
            ) from err
    tip = _branch_tip(repo, branch)
    if tip != expected:
        raise _blocked(
            "delivery_missing",
            f"Branch {branch!r} is at {tip[:12]} after merge-back, not"
            f" {expected[:12]}.",
            {"repo_path": str(repo), "common_dir": target["common_dir"]},
            target,
            expected,
            tip,
        )


def _execution_head(store: TaskStore, task_id: str, repo: dict[str, Any]) -> str:
    repo_path = Path(repo["repo_path"])
    head = task_git.run_git(repo_path, "rev-parse", "HEAD").strip()
    done = [
        step["detail"]["head"]
        for step in store.steps_for(task_id, kind="commit_done")
        if step["detail"].get("repo") == repo["repo_path"]
    ]
    if done:
        if head != done[-1]:
            raise SnowError(
                "delivery_missing",
                f"HEAD of {repo['repo_path']!r} is {head[:12]}, not the verified"
                f" commit {done[-1][:12]}.",
                next_steps=("Inspect the repository. Snow did not move the delivery branch.",),
                details={"repo": repo["repo_path"], "head": head, "expected": done[-1]},
            )
        return head
    if head != repo["baseline_head"]:
        raise SnowError(
            "delivery_missing",
            f"Repository {repo['repo_path']!r} was recorded as unchanged but HEAD"
            f" moved from {repo['baseline_head'][:12]} to {head[:12]}.",
            next_steps=("Inspect the repository. Snow did not move the delivery branch.",),
            details={"repo": repo["repo_path"], "head": head},
        )
    return head


def _record_land(
    store: TaskStore,
    task_id: str,
    repo: dict[str, Any],
    target: dict[str, Any],
    expected: str,
    base: str,
    *,
    no_change: bool,
) -> dict[str, Any]:
    detail = {
        "common_dir": repo["common_dir"],
        "branch": target["branch"],
        "source_path": target["source_path"],
        "repo": repo["repo_path"],
        "head": expected,
        "base": base,
        "no_change": no_change,
    }
    store.add_step(task_id, "finalize", "delivery_landed", detail)
    return detail


def _landed(store: TaskStore, task_id: str) -> dict[str, dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for step in store.steps_for(task_id, kind="delivery_landed"):
        common = step["detail"].get("common_dir")
        if common:
            found[common] = step["detail"]
    return found


def _bases(store: TaskStore, task_id: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for step in store.steps_for(task_id, kind="delivery_base"):
        common = step["detail"].get("common_dir")
        head = step["detail"].get("head")
        if common and head:
            found[common] = head
    return found


def _branch_tip(repo: Path, branch: str) -> str:
    try:
        return task_git.run_git(repo, "rev-parse", f"refs/heads/{branch}").strip()
    except SnowError as err:
        raise SnowError(
            "delivery_missing",
            f"Branch {branch!r} is not in the repository at {str(repo)!r}.",
            next_steps=("Restore the branch, then resume. Snow did not recreate it.",),
            details={"repo": str(repo), "branch": branch},
        ) from err


def _blocked(
    code: str,
    message: str,
    repo: dict[str, Any],
    target: dict[str, Any],
    expected: str,
    tip: str,
    extra: dict[str, Any] | None = None,
) -> SnowError:
    details = {
        "repo": repo.get("repo_path"),
        "branch": target["branch"],
        "source": target.get("source_path"),
        "expected": expected,
        "target_head": tip,
        **(extra or {}),
    }
    return SnowError(
        code,
        message,
        next_steps=(
            "The verified commits stay on the execution checkout and the"
            " delivery branch was not moved. Fix the reported blocker, then"
            " resume; Snow reuses a merge-back that already landed.",
        ),
        details=details,
    )


def _assert_agent_stopped(store: TaskStore, task: dict[str, Any]) -> None:
    from .util import group_alive, process_alive

    for stage in ("commit", "implement", "preflight"):
        attempt = store.active_attempt(task["task_id"], stage)
        if attempt is None:
            continue
        pid = attempt.get("agent_pid")
        if pid and (
            process_alive(pid, attempt.get("agent_started_at"))
            or (process_start_time_alive(pid) and group_alive(int(pid)))
        ):
            raise SnowError(
                "agent_processes_alive",
                "The agent can still write. Snow will not merge until that"
                " process group has stopped.",
                next_steps=("Wait for the agent to exit. Snow retries this check.",),
                details={"pgid": pid, "stage": stage},
            )


def process_start_time_alive(pid: int) -> bool:
    from .util import process_start_time

    return process_start_time(pid) is None


def _decode_detail(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _step_detail(step: dict[str, Any]) -> dict[str, Any]:
    return _decode_detail(step.get("detail"))
