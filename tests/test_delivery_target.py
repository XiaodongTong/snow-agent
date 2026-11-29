"""Delivery-branch binding, queue sharing and merge-back (no daemon).

Real git repositories and a real TaskStore. The daemon-level handoff of two
isolation worktrees lives in test_delegation_loop.py.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from snow_agent.core import delegation, task_delivery, task_git, task_stop
from snow_agent.core.errors import SnowError
from snow_agent.core.task_store import TaskStore


def git(*args: str, cwd: Path) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True
    )
    return proc.stdout.strip()


def make_repo(path: Path, branch: str = "main") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git("init", "-q", "-b", branch, cwd=path)
    git("config", "user.email", "test@snow.invalid", cwd=path)
    git("config", "user.name", "Snow Test", cwd=path)
    (path / "README.md").write_text("# test\n", encoding="utf-8")
    git("add", "-A", cwd=path)
    git("commit", "-q", "-m", "init", cwd=path)
    return path


def commit_file(repo: Path, name: str, content: str, message: str) -> str:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    git("add", "-A", cwd=repo)
    git("commit", "-q", "-m", message, cwd=repo)
    return git("rev-parse", "HEAD", cwd=repo)


def submit(
    store: TaskStore,
    repo: Path,
    key: str,
    *,
    deliver_from: Path | None = None,
    workflow: str | None = None,
) -> dict:
    return delegation.submit_task(
        cwd=str(repo),
        agent="codex",
        input_text="plan",
        idempotency_key=key,
        store=store,
        deliver_from=str(deliver_from) if deliver_from else None,
        workflow=workflow,
    )


def freeze_at(store: TaskStore, task_id: str, repo: Path) -> None:
    git_dir, common_dir = task_git.repo_identity(repo)
    store.freeze_repos(
        task_id,
        [
            {
                "repo_path": str(repo.resolve()),
                "git_dir": git_dir,
                "common_dir": common_dir,
                "baseline_head": git("rev-parse", "HEAD", cwd=repo),
                "baseline_branch": task_git.named_branch(repo) or "",
            }
        ],
    )


def test_binds_checkout_branch_from_root_subdir_and_deliver_from(
    snow_config: Path, tmp_path: Path
) -> None:
    store = TaskStore()
    store.init()
    origin = make_repo(tmp_path / "origin")
    git("checkout", "-q", "-b", "feature", cwd=origin)
    nested = origin / "pkg"
    nested.mkdir()
    wt = tmp_path / "iso"
    git("worktree", "add", "-q", "-b", "iso", str(wt), "feature", cwd=origin)

    on_feature = submit(store, origin, "root")
    on_subdir = submit(store, nested, "subdir")
    on_iso = submit(store, wt, "iso", deliver_from=origin)
    assert on_feature["delivery"][0]["branch"] == "feature"
    assert on_subdir["delivery"][0]["branch"] == "feature"
    assert on_iso["delivery"][0]["branch"] == "feature"
    assert "iso" not in on_iso["delivery"][0]["branch"]

    peers = store.queue_peers(store.get_task(on_feature["task_id"]))
    assert [item["task_id"] for item in peers] == [
        on_feature["task_id"], on_subdir["task_id"], on_iso["task_id"],
    ]
    assert store.claim_task(on_feature["task_id"], 11, "t1") is True
    assert store.claim_task(on_subdir["task_id"], 12, "t2") is False
    assert store.claim_task(on_iso["task_id"], 13, "t3") is False
    store.update_task(on_feature["task_id"], state="completed")
    assert store.claim_task(on_subdir["task_id"], 12, "t2") is True

    git("checkout", "-q", "-b", "elsewhere", cwd=origin)
    assert store.delivery_targets(on_feature["task_id"])[0]["branch"] == "feature"
    other = tmp_path / "other"
    git("worktree", "add", "-q", "-b", "side", str(other), "main", cwd=origin)
    side = submit(store, other, "side")
    assert side["delivery"][0]["branch"] == "side"
    assert store.claim_task(side["task_id"], 14, "t4") is True


def test_unverifiable_target_is_reported_before_a_task_exists(
    snow_config: Path, tmp_path: Path
) -> None:
    store = TaskStore()
    store.init()
    origin = make_repo(tmp_path / "origin")
    git("checkout", "-q", "--detach", cwd=origin)
    with pytest.raises(SnowError) as detached:
        submit(store, origin, "detached")
    assert detached.value.code == "delivery_target_unverified"
    assert "branch name" in " ".join(detached.value.next_steps)
    assert store.list_tasks() == []

    git("checkout", "-q", "-b", "feature", cwd=origin)
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(SnowError) as missing:
        submit(store, origin, "bad-origin", deliver_from=plain)
    assert missing.value.code == "delivery_target_unverified"
    assert store.list_tasks() == []

    other = make_repo(tmp_path / "other")
    with pytest.raises(SnowError) as unpaired:
        submit(store, origin, "unpaired", deliver_from=other)
    assert unpaired.value.code == "delivery_target_unverified"
    assert store.list_tasks() == []

    queued = submit(store, plain, "not-git")
    assert queued["state"] == "queued"
    assert queued["delivery"] == []


def test_catch_up_fast_forwards_and_refuses_a_dirty_checkout(
    snow_config: Path, tmp_path: Path
) -> None:
    store = TaskStore()
    store.init()
    origin = make_repo(tmp_path / "origin")
    git("checkout", "-q", "-b", "feature", cwd=origin)
    wt = tmp_path / "iso"
    git("worktree", "add", "-q", "-b", "iso", str(wt), "feature", cwd=origin)
    landed = commit_file(origin, "landed.txt", "from earlier\n", "earlier")
    task = submit(store, wt, "catch", deliver_from=origin)
    repos = task_git.discover_repos(wt)
    updated = task_delivery.catch_up(store, store.get_task(task["task_id"]), repos)
    assert git("rev-parse", "HEAD", cwd=wt) == landed
    assert updated[0].baseline_head == landed
    assert store.steps_for(task["task_id"], kind="delivery_base")[0]["detail"]["head"] == landed

    behind = tmp_path / "behind"
    git("worktree", "add", "-q", "-b", "iso-dirty", str(behind), "feature~1", cwd=origin)
    dirty = submit(store, behind, "dirty", deliver_from=origin)
    (behind / "scratch.txt").write_text("keep\n", encoding="utf-8")
    before = git("rev-parse", "HEAD", cwd=behind)
    with pytest.raises(SnowError) as err:
        task_delivery.catch_up(
            store, store.get_task(dirty["task_id"]), task_git.discover_repos(behind)
        )
    assert err.value.code == "delivery_catchup_failed"
    assert git("rev-parse", "HEAD", cwd=behind) == before
    assert (behind / "scratch.txt").read_text(encoding="utf-8") == "keep\n"


def test_land_fast_forwards_and_blocks_without_moving_either_side(
    snow_config: Path, tmp_path: Path
) -> None:
    store = TaskStore()
    store.init()
    origin = make_repo(tmp_path / "origin")
    main_head = git("rev-parse", "HEAD", cwd=origin)
    git("checkout", "-q", "-b", "feature", cwd=origin)
    wt = tmp_path / "iso"
    git("worktree", "add", "-q", "-b", "iso", str(wt), "feature", cwd=origin)
    task = submit(store, wt, "land", deliver_from=origin)
    task_delivery.catch_up(store, store.get_task(task["task_id"]), task_git.discover_repos(wt))
    expected = commit_file(wt, "added.txt", "new\n", "implement")
    freeze_at(store, task["task_id"], wt)
    base = git("rev-parse", "feature", cwd=origin)

    (origin / "user.txt").write_text("dirty\n", encoding="utf-8")
    with pytest.raises(SnowError) as dirty:
        task_delivery.land(store, store.get_task(task["task_id"]))
    assert dirty.value.code == "delivery_worktree_dirty"
    assert "delivery branch was not moved" in " ".join(dirty.value.next_steps)
    assert git("rev-parse", "feature", cwd=origin) == base
    assert git("rev-parse", "HEAD", cwd=wt) == expected
    (origin / "user.txt").unlink()

    external = commit_file(origin, "external.txt", "other\n", "external")
    with pytest.raises(SnowError) as advanced:
        task_delivery.land(store, store.get_task(task["task_id"]))
    assert advanced.value.code == "delivery_advanced"
    assert git("rev-parse", "feature", cwd=origin) == external
    assert git("rev-parse", "HEAD", cwd=wt) == expected
    git("reset", "-q", "--hard", base, cwd=origin)

    landed = task_delivery.land(store, store.get_task(task["task_id"]))
    assert git("rev-parse", "feature", cwd=origin) == expected
    assert git("rev-parse", "main", cwd=origin) == main_head
    assert landed[0]["head"] == expected
    view = delegation.task_view(store.get_task(task["task_id"]), store=store)
    assert view["delivery"][0]["landed_head"] == expected
    assert view["delivery"][0]["branch"] == "feature"
    again = task_delivery.land(store, store.get_task(task["task_id"]))
    assert again[0]["head"] == expected
    assert len(store.steps_for(task["task_id"], kind="delivery_landed")) == 1


def test_land_records_a_merge_that_already_reached_the_branch(
    snow_config: Path, tmp_path: Path
) -> None:
    store = TaskStore()
    store.init()
    origin = make_repo(tmp_path / "origin")
    git("checkout", "-q", "-b", "feature", cwd=origin)
    wt = tmp_path / "iso"
    git("worktree", "add", "-q", "-b", "iso", str(wt), "feature", cwd=origin)
    task = submit(store, wt, "reuse", deliver_from=origin)
    task_delivery.catch_up(store, store.get_task(task["task_id"]), task_git.discover_repos(wt))
    expected = commit_file(wt, "added.txt", "new\n", "implement")
    freeze_at(store, task["task_id"], wt)
    git("merge", "-q", "--ff-only", expected, cwd=origin)
    before = git("rev-parse", "feature", cwd=origin)
    task_delivery.land(store, store.get_task(task["task_id"]))
    assert git("rev-parse", "feature", cwd=origin) == before == expected
    assert store.steps_for(task["task_id"], kind="delivery_landed")[0]["detail"]["head"] == expected


def test_direct_checkout_records_commit_and_no_change(
    snow_config: Path, tmp_path: Path
) -> None:
    store = TaskStore()
    store.init()
    origin = make_repo(tmp_path / "origin")
    task = submit(store, origin, "direct")
    task_delivery.catch_up(
        store, store.get_task(task["task_id"]), task_git.discover_repos(origin)
    )
    expected = commit_file(origin, "added.txt", "on main\n", "implement")
    freeze_at(store, task["task_id"], origin)
    count = len(git("log", "--oneline", cwd=origin).splitlines())
    landed = task_delivery.land(store, store.get_task(task["task_id"]))
    assert landed[0]["head"] == expected
    assert landed[0]["no_change"] is False
    assert len(git("log", "--oneline", cwd=origin).splitlines()) == count

    idle_repo = make_repo(tmp_path / "idle")
    idle = submit(store, idle_repo, "idle")
    task_delivery.catch_up(
        store, store.get_task(idle["task_id"]), task_git.discover_repos(idle_repo)
    )
    freeze_at(store, idle["task_id"], idle_repo)
    head = git("rev-parse", "HEAD", cwd=idle_repo)
    recorded = task_delivery.land(store, store.get_task(idle["task_id"]))
    assert recorded[0]["no_change"] is True
    assert git("rev-parse", "HEAD", cwd=idle_repo) == head


def test_partial_land_refuses_cancel_and_reuses_the_landed_repo(
    snow_config: Path, tmp_path: Path
) -> None:
    store = TaskStore()
    store.init()
    origin = tmp_path / "origin"
    iso = tmp_path / "iso"
    origin_a = make_repo(origin / "a")
    origin_b = make_repo(origin / "b")
    iso_a = iso / "a"
    iso_b = iso / "b"
    git("worktree", "add", "-q", "-b", "iso-a", str(iso_a), "main", cwd=origin_a)
    git("worktree", "add", "-q", "-b", "iso-b", str(iso_b), "main", cwd=origin_b)
    task = submit(store, iso, "partial", deliver_from=origin)
    row = store.get_task(task["task_id"])
    task_delivery.catch_up(store, row, task_git.discover_repos(iso))
    commit_file(iso_a, "a.txt", "a\n", "a")
    commit_file(iso_b, "b.txt", "b\n", "b")
    git_dir_a, common_a = task_git.repo_identity(iso_a)
    git_dir_b, common_b = task_git.repo_identity(iso_b)
    store.freeze_repos(
        task["task_id"],
        [
            {
                "repo_path": str(iso_a.resolve()),
                "git_dir": git_dir_a,
                "common_dir": common_a,
                "baseline_head": git("rev-parse", "HEAD", cwd=iso_a),
                "baseline_branch": "iso-a",
            },
            {
                "repo_path": str(iso_b.resolve()),
                "git_dir": git_dir_b,
                "common_dir": common_b,
                "baseline_head": git("rev-parse", "HEAD", cwd=iso_b),
                "baseline_branch": "iso-b",
            },
        ],
    )
    (origin_b / "dirty.txt").write_text("keep\n", encoding="utf-8")
    with pytest.raises(SnowError) as blocked:
        task_delivery.land(store, store.get_task(task["task_id"]))
    assert blocked.value.code == "delivery_worktree_dirty"
    assert git("rev-parse", "main", cwd=origin_a) == git("rev-parse", "HEAD", cwd=iso_a)
    assert git("rev-parse", "main", cwd=origin_b) != git("rev-parse", "HEAD", cwd=iso_b)
    refusal = task_stop.complete_stop(store, task["task_id"], "cancel")
    assert refusal["delivery_kept"] is True
    assert store.get_task(task["task_id"])["state"] == "blocked"
    assert store.get_task(task["task_id"])["blocked_reason"] == "delivery_incomplete"
    (origin_b / "dirty.txt").unlink()
    task_delivery.land(store, store.get_task(task["task_id"]))
    assert git("rev-parse", "main", cwd=origin_b) == git("rev-parse", "HEAD", cwd=iso_b)
    landed = store.steps_for(task["task_id"], kind="delivery_landed")
    assert len(landed) == 2
    assert landed[0]["detail"]["head"] == git("rev-parse", "HEAD", cwd=iso_a)


def test_legacy_task_requires_deliver_from_before_it_continues(
    snow_config: Path, tmp_path: Path
) -> None:
    store = TaskStore()
    store.init()
    origin = make_repo(tmp_path / "origin")
    git("checkout", "-q", "-b", "feature", cwd=origin)
    task = submit(store, origin, "legacy")
    freeze_at(store, task["task_id"], origin)
    with store.connect() as conn:
        conn.execute("DELETE FROM delivery_targets WHERE task_id=?", (task["task_id"],))
    store.set_blocked(task["task_id"], "delivery_target_required", {"message": "missing"})
    with pytest.raises(SnowError) as missing:
        delegation.resume_task(task["task_id"], store=store)
    assert missing.value.code == "delivery_target_required"
    resumed = delegation.resume_task(
        task["task_id"], store=store, deliver_from=str(origin)
    )
    assert resumed["state"] == "queued"
    assert store.delivery_targets(task["task_id"])[0]["branch"] == "feature"
    assert store.steps_for(task["task_id"], kind="delivery_base")


def _paths(root: Path) -> set[str]:
    return {item.repo_path for item in task_git.discover_repos(root)}


def _detach(repo: Path) -> None:
    git("checkout", "-q", "--detach", cwd=repo)


def test_ignored_detached_checkout_is_not_a_delivery_repo(
    snow_config: Path, tmp_path: Path
) -> None:
    store = TaskStore()
    store.init()
    parent = make_repo(tmp_path / "parent")
    (parent / ".gitignore").write_text("/vendor/*\n", encoding="utf-8")
    git("add", "-A", cwd=parent)
    git("commit", "-q", "-m", "ignore vendor", cwd=parent)
    upstream = make_repo(parent / "vendor" / "upstream")
    _detach(upstream)

    submitted = submit(store, parent, "ignored-detached")
    repos = {Path(item["repo"]).resolve() for item in submitted["delivery"]}
    assert repos == {parent.resolve()}
    assert submitted["delivery"][0]["branch"] == "main"
    assert str(upstream.resolve()) not in _paths(parent)
    assert store.list_tasks()


def test_unignored_nested_repo_enters_delivery(
    snow_config: Path, tmp_path: Path
) -> None:
    store = TaskStore()
    store.init()
    parent = make_repo(tmp_path / "parent")
    nested = make_repo(parent / "packages" / "lib", branch="lib-line")
    deeper = make_repo(nested / "deeper", branch="inner-line")

    submitted = submit(store, parent, "nested-kept")
    repos = {Path(item["repo"]).resolve() for item in submitted["delivery"]}
    branches = {item["branch"] for item in submitted["delivery"]}
    assert repos == {parent.resolve(), nested.resolve()}
    assert branches == {"main", "lib-line"}
    assert str(deeper.resolve()) not in _paths(parent)


def test_ignored_child_repo_is_not_part_of_this_task(
    snow_config: Path, tmp_path: Path
) -> None:
    store = TaskStore()
    store.init()
    parent = make_repo(tmp_path / "parent")
    (parent / ".gitignore").write_text("/side-project\n", encoding="utf-8")
    git("add", "-A", cwd=parent)
    git("commit", "-q", "-m", "ignore child", cwd=parent)
    child = make_repo(parent / "side-project", branch="feature")

    submitted = submit(store, parent, "parent-task")
    assert {Path(item["repo"]).resolve() for item in submitted["delivery"]} == {parent.resolve()}
    assert str(child.resolve()) not in _paths(parent)

    own = submit(store, child, "child-task")
    assert {Path(item["repo"]).resolve() for item in own["delivery"]} == {child.resolve()}
    assert own["delivery"][0]["branch"] == "feature"


def test_unignored_detached_repo_is_still_unverified(
    snow_config: Path, tmp_path: Path
) -> None:
    store = TaskStore()
    store.init()
    parent = make_repo(tmp_path / "parent")
    nested = make_repo(parent / "packages" / "lib", branch="lib-line")
    _detach(nested)
    with pytest.raises(SnowError) as err:
        submit(store, parent, "detached-nested")
    assert err.value.code == "delivery_target_unverified"
    missing = [item["repo"] for item in err.value.details["missing"]]
    assert str(nested.resolve()) in missing
    assert store.list_tasks() == []


def test_changes_in_an_ignored_repo_do_not_block_or_get_touched(
    snow_config: Path, tmp_path: Path
) -> None:
    store = TaskStore()
    store.init()
    parent = make_repo(tmp_path / "parent")
    (parent / ".gitignore").write_text("/vendor/*\n", encoding="utf-8")
    git("add", "-A", cwd=parent)
    git("commit", "-q", "-m", "ignore vendor", cwd=parent)
    ignored = make_repo(parent / "vendor" / "readonly")
    _detach(ignored)
    head = git("rev-parse", "HEAD", cwd=ignored)
    branches = git("branch", cwd=ignored)
    submitted = submit(store, parent, "bounds")
    task = store.get_task(submitted["task_id"])
    task_delivery.require_bound(store, task)
    freeze_at(store, submitted["task_id"], parent)
    (parent / "task.txt").write_text("from the task\n", encoding="utf-8")
    (ignored / "README.md").write_text("dirty\n", encoding="utf-8")

    # Ignored repo changes (dirty or committed) never block the owning task.
    task_delivery.require_bound(store, store.get_task(submitted["task_id"]))
    assert git("rev-parse", "HEAD", cwd=ignored) == head
    assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=ignored) == "HEAD"
    assert git("branch", cwd=ignored) == branches
    assert git("status", "--porcelain", cwd=ignored) != ""
    task_stop.rollback_task_changes(store, store.get_task(submitted["task_id"]))
    assert not (parent / "task.txt").exists()
    assert (ignored / "README.md").read_text(encoding="utf-8") == "dirty\n"
    assert git("rev-parse", "HEAD", cwd=ignored) == head
    assert str(ignored.resolve()) not in _paths(parent)

    # Committing in the ignored repo also does not interfere with landing.
    new_ignored_head = commit_file(ignored, "README.md", "committed\n", "external")
    assert new_ignored_head != head
    task_delivery.land(store, store.get_task(submitted["task_id"]))
    assert git("rev-parse", "HEAD", cwd=ignored) == new_ignored_head


def test_subrepo_manual_commit_before_mainline_land_succeeds(
    snow_config: Path, tmp_path: Path
) -> None:
    store = TaskStore()
    store.init()
    parent = make_repo(tmp_path / "parent")
    nested = make_repo(parent / "packages" / "lib", branch="lib-line")
    submitted = submit(store, parent, "subrepo-head-move")
    task_id = submitted["task_id"]
    discovered = task_delivery.catch_up(
        store, store.get_task(task_id), task_git.discover_repos(parent)
    )
    store.freeze_repos(
        task_id,
        [
            {
                "repo_path": r.repo_path,
                "git_dir": r.git_dir,
                "common_dir": r.common_dir,
                "baseline_head": r.baseline_head,
                "baseline_branch": r.baseline_branch or "",
            }
            for r in discovered
        ],
    )
    # User edits and commits inside the managed nested repo before mainline finishes.
    nested_head = commit_file(nested, "note.txt", "side fix\n", "side fix")
    main_head = commit_file(parent, "app.py", "print('ok')\n", "main feature")
    store.add_step(
        task_id,
        "commit",
        "commit_done",
        {"repo": str(parent.resolve()), "head": main_head},
    )
    landed = task_delivery.land(store, store.get_task(task_id))
    by_repo = {item["repo"]: item for item in landed}
    assert by_repo[str(parent.resolve())]["head"] == main_head
    assert by_repo[str(nested.resolve())]["head"] == nested_head


def test_discovery_obeys_check_ignore_rules(tmp_path: Path) -> None:
    parent = make_repo(tmp_path / "parent")
    (parent / ".gitignore").write_text(
        "/external/*\n!/external/kept/\n", encoding="utf-8"
    )
    git("add", "-A", cwd=parent)
    git("commit", "-q", "-m", "ignore external contents", cwd=parent)
    readonly = make_repo(parent / "external" / "readonly")
    _detach(readonly)
    kept = make_repo(parent / "external" / "kept", branch="kept-line")
    wrapped = make_repo(parent / "external" / "wrap" / "inner", branch="inner-line")
    (parent / ".git" / "info" / "exclude").write_text("secret-tool/\n", encoding="utf-8")
    secret = make_repo(parent / "secret-tool", branch="secret-line")
    excludes = tmp_path / "global.excludes"
    excludes.write_text("global-skip/\n", encoding="utf-8")
    git("config", "core.excludesFile", str(excludes), cwd=parent)
    skipped = make_repo(parent / "global-skip", branch="skip-line")

    paths = _paths(parent)
    assert str(parent.resolve()) in paths
    assert str(kept.resolve()) in paths
    assert str(readonly.resolve()) not in paths
    assert str(wrapped.resolve()) not in paths
    assert str(secret.resolve()) not in paths
    assert str(skipped.resolve()) not in paths
