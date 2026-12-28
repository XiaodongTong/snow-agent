"""Unit tests for the delegation core: store, contracts, git boundary,
transport RPC and CLI wiring (no daemon, no agent)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from snow_agent.cli.app import run_cli
from snow_agent.core import (
    agent_adapters,
    delegation,
    task_archive,
    task_contract,
    task_git,
    task_stop,
    task_transport,
)
from snow_agent.core import platform_proc as pp
from snow_agent.core.agent_adapters import probe_target
from snow_agent.core.errors import SnowError
from snow_agent.core.task_store import TaskStore
from snow_agent.runtime.worker import Worker, _Locks


def git(*args: str, cwd: Path) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True
    )
    return proc.stdout.strip()


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git("init", "-q", "-b", "main", cwd=path)
    git("config", "user.email", "test@snow.invalid", cwd=path)
    git("config", "user.name", "Snow Test", cwd=path)
    (path / "README.md").write_text("# test\n", encoding="utf-8")
    git("add", "-A", cwd=path)
    git("commit", "-q", "-m", "init", cwd=path)
    return path


def _task_cards(text: str) -> list[dict]:
    """Parse task list blocks: head line, metadata line, optional plan line."""
    cards: list[dict] = []
    lines = text.splitlines()
    indent = " " * 19
    index = 0
    while index < len(lines):
        match = re.match(r"^  (\d{2})  (\[[a-z]+\]\s*)  (.*)$", lines[index])
        if match is None:
            index += 1
            continue
        card = {
            "ordinal": match.group(1),
            "badge": match.group(2),
            "title": match.group(3),
            "head": lines[index],
            "meta": lines[index + 1],
            "plan": None,
        }
        if index + 2 < len(lines) and lines[index + 2].startswith(f"{indent}↳ "):
            card["plan"] = lines[index + 2]
        cards.append(card)
        index += 3 if card["plan"] else 2
    return cards


# ---- task store ----------------------------------------------------------------


def test_socket_path_uses_filesystem_bytes_and_isolates_deployments(monkeypatch) -> None:
    task_id = "t-0123456789abcdef"
    if os.name == "nt":
        root = Path.cwd() / ("配" * 50)
        path = TaskStore(root).socket_path(task_id)
        assert path == TaskStore(root).task_dir(task_id) / "task.sock"
        assert path != TaskStore(root / "other").socket_path(task_id)
        return
    base = Path("/tmp") / ("配" * 20)
    size = len(os.fsencode(TaskStore(base).task_dir(task_id) / "task.sock"))
    short = TaskStore(Path(str(base) + "x" * (103 - size)))
    legacy = short.task_dir(task_id) / "task.sock"
    assert len(os.fsencode(legacy)) == 103
    assert short.socket_path(task_id) == legacy

    long = TaskStore(Path(str(short.base_dir) + "x"))
    assert len(os.fsencode(long.task_dir(task_id) / "task.sock")) == 104
    path = long.socket_path(task_id)
    assert path.is_absolute() and len(os.fsencode(path)) < 104
    monkeypatch.setenv("TMPDIR", "/tmp/another-tmpdir")
    assert TaskStore(long.base_dir).socket_path(task_id) == path
    assert TaskStore(str(long.base_dir) + "y").socket_path(task_id) != path
    assert long.socket_path("t-0123456789abcdee") != path


def test_store_roundtrip_and_idempotency(snow_config: Path, tmp_path: Path) -> None:
    store = TaskStore()
    store.init()
    task = store.create_task(
        project_key="/proj",
        agent="codex",
        workflow="coding",
        input_path="/tmp/input.md",
        input_sha256="a" * 64,
        idempotency_key="k1",
        fingerprint="f1",
    )
    assert task["state"] == "queued"
    assert task["seq"] == 1
    again = store.create_task(
        project_key="/proj",
        agent="codex",
        workflow="coding",
        input_path="/tmp/input.md",
        input_sha256="a" * 64,
        idempotency_key="k1",
        fingerprint="f1",
    )
    assert again["task_id"] == task["task_id"]
    with pytest.raises(SnowError) as err:
        store.create_task(
            project_key="/proj",
            agent="codex",
            workflow="coding",
            input_path="/tmp/input.md",
            input_sha256="b" * 64,
            idempotency_key="k1",
            fingerprint="f2",
        )
    assert err.value.code == "idempotency_conflict"
    second = store.create_task(
        project_key="/proj",
        agent="codex",
        workflow="coding",
        input_path="/tmp/input2.md",
        input_sha256="c" * 64,
        idempotency_key="k2",
        fingerprint="f3",
    )
    assert second["seq"] == 2


def test_concurrent_claimants_preserve_project_fifo(snow_config: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    store = TaskStore(snow_config)
    store.init()

    def create(key: str) -> str:
        return store.create_task(
            project_key="/fifo-project", agent="codex", workflow="coding",
            input_path="input.md", input_sha256="plan-hash",
            idempotency_key=key, fingerprint=key,
        )["task_id"]

    head, tail = create("head"), create("tail")
    barrier = Barrier(3)

    def claim(task_id: str, pid: int) -> tuple[str, int, bool]:
        barrier.wait(timeout=5)
        other_store = TaskStore(snow_config)
        return task_id, pid, other_store.claim_task(task_id, pid, "worker-start")

    with ThreadPoolExecutor(max_workers=3) as executor:
        claims = [
            executor.submit(claim, task_id, pid)
            for task_id, pid in ((head, 101), (head, 102), (tail, 103))
        ]
        winners = [(task, pid) for task, pid, ok in (f.result() for f in claims) if ok]
    assert len(winners) == 1
    assert winners[0][0] == head
    assert store.get_task(head)["worker_pid"] == winners[0][1]
    assert store.get_task(tail)["state"] == "queued"


def test_claim_respects_project_fifo(snow_config: Path) -> None:
    store = TaskStore()
    store.init()
    first = store.create_task(
        project_key="/p", agent="codex", workflow="coding",
        input_path="i", input_sha256="a", idempotency_key="k1", fingerprint="f",
    )
    second = store.create_task(
        project_key="/p", agent="codex", workflow="coding",
        input_path="i", input_sha256="b", idempotency_key="k2", fingerprint="g",
    )
    other = store.create_task(
        project_key="/q", agent="codex", workflow="coding",
        input_path="i", input_sha256="c", idempotency_key="k3", fingerprint="h",
    )
    assert store.claim_task(first["task_id"], 1, "s")
    assert not store.claim_task(second["task_id"], 2, "s")  # earlier task holds the queue
    assert store.claim_task(other["task_id"], 3, "s")  # other project independent
    store.update_task(first["task_id"], state="blocked")
    assert store.claim_task(second["task_id"], 4, "s")
    store.requeue_task(second["task_id"])
    # paused releases the project queue: the later task claims immediately
    store.update_task(first["task_id"], state="paused")
    assert store.claim_task(second["task_id"], 5, "s")
    store.update_task(first["task_id"], state="completed")
    assert store.claim_task(first["task_id"], 6, "s") is False


def test_report_idempotency_and_conflict(snow_config: Path) -> None:
    store = TaskStore()
    store.init()
    task = store.create_task(
        project_key="/p", agent="codex", workflow="coding",
        input_path="i", input_sha256="a", idempotency_key="k", fingerprint="f",
    )
    attempt = store.create_attempt(task["task_id"], "implement", "start")
    report, created = store.record_report(
        task_id=task["task_id"], attempt_id=attempt["attempt_id"],
        stage="implemented", evidence_sha256="x", evidence_path="/e",
    )
    assert created
    dup, created2 = store.record_report(
        task_id=task["task_id"], attempt_id=attempt["attempt_id"],
        stage="implemented", evidence_sha256="x", evidence_path="/e",
    )
    assert not created2 and dup["receipt_id"] == report["receipt_id"]
    with pytest.raises(SnowError) as err:
        store.record_report(
            task_id=task["task_id"], attempt_id=attempt["attempt_id"],
            stage="implemented", evidence_sha256="y", evidence_path="/e",
        )
    assert err.value.code == "report_conflict"


# ---- stage prompts ---------------------------------------------------------------


def test_stage_prompts_are_thin_and_plan_first(tmp_path: Path) -> None:
    task_dir = tmp_path / "task with spaces"
    cli = ["/path with spaces/python", "-m", "snow_agent"]
    implement = task_contract.build_implement_prompt(
        task_id="t-1", input_path=task_dir / "input.md", task_dir=task_dir, cli_argv=cli,
    )
    assert implement.startswith("Goal: Complete the plan")
    for requirement in ("current code", "goals", "acceptance criteria", "self-tests",
                        "original plan file", "harnesses", "tests, docs and instructions"):
        assert requirement in implement
    commit = task_contract.build_commit_prompt(task_id="t-1", task_dir=task_dir, cli_argv=cli)
    assert "accurate commit message" in commit
    assert "Do not modify code or the original plan file" in commit
    for stage in ("implemented", "committed"):
        missing = task_contract.build_missing_report_prompt(
            task_id="t-1", stage=stage, task_dir=task_dir, cli_argv=cli,
        )
        assert "Do not repeat completed work" in missing
        assert ("pass self-tests" in missing) == (stage == "implemented")
        assert ("Do not modify code" in missing) == (stage == "committed")
        assert (str(task_dir / "input.md") in missing) == (stage == "implemented")
        for prompt in (implement, commit, missing):
            assert "task report --help" in prompt
            assert "Do not run git commit" in prompt
            assert "'/path with spaces/python'" in prompt
            assert not any("\u4e00" <= c <= "\u9fff" for c in prompt)
            for internal in ("schema_version", "products/", "commit.py", "parent", "token"):
                assert internal not in prompt
            assert len(prompt) < 1100
        recovery = task_contract.build_credential_recovery_prompt(
            task_id="t-1", stage=stage, task_dir=task_dir, cli_argv=cli,
        )
        assert "credential expired" in recovery
        assert "task report --help" in recovery
        assert "Do not run git commit" in recovery
        assert not any("\u4e00" <= c <= "\u9fff" for c in recovery)
        for internal in ("schema_version", "products/", "commit.py", "parent", "token"):
            assert internal not in recovery
        assert len(recovery) < 1100
    extra = task_contract.build_addendum_prompt(
        task_id="t-1", input_path=task_dir / "input.md", cli_argv=cli,
    )
    assert all(term in extra for term in (
        "input.md", "task report --help", "Do not repeat", "self-tests", "harnesses",
        "Do not run git commit",
    ))
    assert len(extra) < 1100
    steer = task_contract.build_steer_text(" extra ")
    assert steer.endswith(" extra ") and "precedence" in steer and "report" in steer
    assert task_contract.append_instructions("exact", []) == "exact"
    pending_rec = task_contract.build_pending_commit_recovery_prompt(repos=["/repo/a"])
    assert pending_rec.startswith(task_contract.PENDING_COMMIT_GOAL)
    assert "credential expired" in pending_rec
    assert not any("\u4e00" <= c <= "\u9fff" for c in pending_rec)
    free_rec = task_contract.build_free_credential_recovery_prompt()
    assert "credential expired" in free_rec
    assert not any("\u4e00" <= c <= "\u9fff" for c in free_rec)


def test_launched_prompt_appends_report_notice_for_every_agent(
    snow_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker appends the report notice; the caller's text stays first."""
    from snow_agent.core import agent_adapters

    captured: dict[str, object] = {}

    class _Proc:
        pid = None
        credential_expires_at = None
        session_id = None

    class _Adapter:
        def start(self, spec):
            captured["spec"] = spec
            return _Proc()

        def resume(self, _session_id, spec):
            captured["spec"] = spec
            return _Proc()

    monkeypatch.setattr(agent_adapters, "adapter_for", lambda _name: _Adapter)
    store = TaskStore()
    store.init()
    user = "USER PROMPT stays verbatim"
    agents = ("codex", "opencode", "claude-code", "antigravity", "zcode", "cursor")
    cases = (
        ("free", "implement", "--stage done", False),
        ("coding", "implement", "--stage implemented", False),
        ("coding", "commit", "--stage committed", True),
    )
    for agent in agents:
        for workflow, stage, marker, allows_committed in cases:
            task = store.create_task(
                project_key="/tmp/proj",
                agent=agent,
                workflow=workflow,
                input_path="input.md",
                input_sha256="abc",
                idempotency_key=f"{agent}-{workflow}-{stage}",
                fingerprint=f"fp-{agent}-{workflow}-{stage}",
            )
            worker = Worker(store, task["task_id"])
            worker._launch_round(store.get_task(task["task_id"]), stage, user, authorized=True)
            prompt = captured["spec"].prompt
            assert prompt.startswith(user), agent
            assert user in prompt.split(task_contract.REPORT_NOTICE_MARK, 1)[0]
            notice = prompt.split(task_contract.REPORT_NOTICE_MARK, 1)[1]
            assert task["task_id"] in notice
            assert "TASK_ID:" not in notice
            assert "Task directory:" not in notice
            assert str(store.task_dir(task["task_id"])) not in notice
            assert marker in notice
            assert "task report" in notice
            assert "A chat reply is not completion" in notice
            assert ("--stage committed" in notice) is allows_committed
            if workflow == "free":
                assert "Do not assume a later commit" in notice
            if workflow == "coding" and stage == "implement":
                assert "before any commit" in notice
            assert prompt == task_contract.append_report_notice(user, task, stage, store)
            if agent == "zcode" and workflow == "free":
                from snow_agent.core import task_addenda

                store.create_task_layout(task["task_id"])
                path = store.task_dir(task["task_id"]) / "input.md"
                path.write_text(user)
                store.update_task(task["task_id"], input_path=str(path))
                task_addenda.append_instruction(store, task["task_id"], "private-marker")
                worker._launch_round(store.get_task(task["task_id"]), stage, user, authorized=True)
                combined = captured["spec"].prompt
                assert combined.startswith(user)
                pos = combined.index("private-marker")
                assert combined.index(task_contract.ADDENDUM_MARK) < pos
                assert pos < combined.index(task_contract.REPORT_NOTICE_MARK)


# ---- evidence contract -----------------------------------------------------------


def test_implemented_evidence_contract(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    (repo / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
    snapshots = {str(repo): task_git.snapshot_repo(repo)}
    base = {
        "schema_version": 1, "summary": "Done", "plan_adjustments": "Reviewed; none",
        "tests": "pytest passed", "tests_passed": True, "no_change": False,
    }
    assert task_contract.validate_implemented_evidence(base, snapshots=snapshots) == {
        "no_change": False,
    }
    for key in base:
        bad = {k: v for k, v in base.items() if k != key}
        with pytest.raises(SnowError) as err:
            task_contract.validate_implemented_evidence(bad, snapshots=snapshots)
        assert err.value.next_steps
    for bad in (dict(base, tests_passed=False), dict(base, tests_passed=1),
                dict(base, summary=" "), dict(base, no_change=True),
                dict(base, schema_version=True)):
        with pytest.raises(SnowError):
            task_contract.validate_implemented_evidence(bad, snapshots=snapshots)


def test_committed_evidence_contract() -> None:
    assert task_contract.validate_committed_evidence({
        "schema_version": 1, "commit_message": "feat: complete plan\n\nDetails",
    }).startswith("feat:")
    for bad in ({"schema_version": 1}, {"schema_version": 1, "commit_message": " "},
                {"schema_version": 1, "commit_message": "x" * (65536 + 1)},
                {"schema_version": 1, "commit_message": "bad\x00message"}):
        with pytest.raises(SnowError) as err:
            task_contract.validate_committed_evidence(bad)
        assert err.value.next_steps


# ---- git boundary -----------------------------------------------------------------


def test_repo_identity_absolute_common_dir_outside_cwd(tmp_path: Path, monkeypatch) -> None:
    """Worker cwd outside the repo must not collapse distinct repos to /.git."""
    first = make_repo(tmp_path / "IMTalk_Web")
    second = make_repo(tmp_path / "meishiagents-client")
    outside = tmp_path / "worker-cwd"
    outside.mkdir()
    monkeypatch.chdir(outside)

    first_git, first_common = task_git.repo_identity(first)
    second_git, second_common = task_git.repo_identity(second)

    assert Path(first_common).is_absolute()
    assert Path(second_common).is_absolute()
    assert first_common == str((first / ".git").resolve())
    assert second_common == str((second / ".git").resolve())
    assert first_common != second_common
    assert first_git == first_common
    assert second_git == second_common
    assert first_common != str(Path("/.git").resolve())
    assert second_common != str(Path("/.git").resolve())


def test_repo_identity_worktree_shares_common_dir(tmp_path: Path, monkeypatch) -> None:
    """Main worktree and linked worktree share one absolute common_dir lock key."""
    main = make_repo(tmp_path / "main")
    linked = tmp_path / "linked"
    git("worktree", "add", str(linked), cwd=main)
    monkeypatch.chdir(Path("/"))

    main_git, main_common = task_git.repo_identity(main)
    linked_git, linked_common = task_git.repo_identity(linked)

    assert main_common == linked_common
    assert main_common == str((main / ".git").resolve())
    assert Path(main_git).is_absolute()
    assert Path(linked_git).is_absolute()
    assert main_git != linked_git


def test_heal_common_dir_rewrites_cwd_collapsed_path(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    git_dir, common_dir = task_git.repo_identity(repo)
    broken = {
        "repo_path": str(repo),
        "git_dir": git_dir,
        "common_dir": "/.git",
        "baseline_head": "deadbeef",
        "baseline_branch": "main",
    }
    healed = task_git.heal_common_dir(broken)
    assert healed["common_dir"] == common_dir
    assert healed["git_dir"] == git_dir
    # Real git_dir drift must not be silently rewritten.
    drifted = {**broken, "git_dir": str(tmp_path / "other.git")}
    assert task_git.heal_common_dir(drifted) is drifted


def test_worker_heals_stored_common_dir_for_distinct_repo_locks(
    snow_config: Path, tmp_path: Path, monkeypatch,
) -> None:
    """Recovered tasks keep real lock keys even when SQLite still has /.git."""
    first = make_repo(tmp_path / "IMTalk_Web")
    second = make_repo(tmp_path / "meishiagents-client")
    monkeypatch.chdir(Path("/"))
    store = TaskStore()
    store.init()

    def _seed(repo: Path, key: str) -> str:
        git_dir, _common = task_git.repo_identity(repo)
        task = store.create_task(
            project_key=str(repo),
            agent="codex",
            workflow="coding",
            input_path=str(tmp_path / f"{key}.md"),
            input_sha256="a" * 64,
            idempotency_key=key,
            fingerprint=key,
        )
        store.freeze_repos(
            task["task_id"],
            [
                {
                    "repo_path": str(repo),
                    "git_dir": git_dir,
                    "common_dir": "/.git",
                    "baseline_head": git("rev-parse", "HEAD", cwd=repo),
                    "baseline_branch": "main",
                }
            ],
        )
        store.update_task(task["task_id"], stage="implement")
        return task["task_id"]

    first_id = _seed(first, "k1")
    second_id = _seed(second, "k2")
    first_repos = Worker(store, first_id)._frozen_repos()
    second_repos = Worker(store, second_id)._frozen_repos()
    assert first_repos[0]["common_dir"] == str((first / ".git").resolve())
    assert second_repos[0]["common_dir"] == str((second / ".git").resolve())
    assert first_repos[0]["common_dir"] != second_repos[0]["common_dir"]
    assert store.repos_for(first_id)[0]["common_dir"] == first_repos[0]["common_dir"]
    assert store.repos_for(second_id)[0]["common_dir"] == second_repos[0]["common_dir"]

    locks = _Locks(store)
    assert locks.acquire("repo", first_repos[0]["common_dir"])
    assert locks.acquire("repo", second_repos[0]["common_dir"])
    locks.release()


def test_discover_repos_rejects_non_git(tmp_path: Path) -> None:
    (tmp_path / "plain").mkdir()
    with pytest.raises(SnowError) as err:
        task_git.discover_repos(tmp_path / "plain")
    assert err.value.code == "project_not_git"


def test_discover_repos_rejects_git_operation_and_submodules(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    (repo / "stray.txt").write_text("dirt", encoding="utf-8")
    repos = task_git.discover_repos(repo)
    assert [item["repo"] for item in task_git.dirty_worktrees(repo)] == [str(repo.resolve())]
    (repo / ".git" / "MERGE_HEAD").write_text("0" * 40 + "\n", encoding="utf-8")
    with pytest.raises(SnowError) as err:
        task_git.check_git_operation(repos[0])
    assert err.value.code == "git_operation_in_progress"
    (repo / ".git" / "MERGE_HEAD").unlink()
    (repo / "stray.txt").unlink()
    # submodule via gitlink
    sub = make_repo(tmp_path / "sub")
    git("submodule", "add", str(sub), "vendor/sub", cwd=repo) if False else None
    # register a gitlink directly without cloning
    git(
        "update-index", "--add", "--cacheinfo",
        "160000,0000000000000000000000000000000000000001,vendor/sub", cwd=repo,
    )
    with pytest.raises(SnowError) as err:
        task_git.discover_repos(repo)
    assert err.value.code == "submodule_unsupported"


def test_check_pending_commit_verifies_exact_tree_and_ancestry(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    baseline = git("rev-parse", "HEAD", cwd=repo)
    (repo / "proposals").mkdir()
    (repo / "proposals" / "01-plan.md").write_text("# Plan\n", encoding="utf-8")
    snapshot = task_git.snapshot_repo(repo)
    with pytest.raises(SnowError) as err:
        task_git.check_pending_commit(
            repo,
            baseline_head=baseline,
            baseline_branch="main",
            candidate_tree=snapshot.candidate_tree,
        )
    assert err.value.code == "pending_commit_mismatch"
    git("add", "-A", cwd=repo)
    git("commit", "-q", "-m", "docs: add plan", cwd=repo)
    record = task_git.check_pending_commit(
        repo,
        baseline_head=baseline,
        baseline_branch="main",
        candidate_tree=snapshot.candidate_tree,
    )
    assert record == {
        "repo": str(repo),
        "parent": baseline,
        "head": git("rev-parse", "HEAD", cwd=repo),
    }


def test_legacy_code_change_workflow_alias_normalizes_to_coding(
    snow_config: Path, tmp_path: Path
) -> None:
    repo = make_repo(tmp_path / "repo")
    store = TaskStore()
    store.init()
    submitted = delegation.submit_task(
        cwd=str(repo),
        agent="codex",
        input_text="Plan text",
        workflow="code-change",
        idempotency_key="legacy-wf-key",
        store=store,
    )
    assert submitted["workflow"] == "coding"
    dup = delegation.submit_task(
        cwd=str(repo),
        agent="codex",
        input_text="Plan text",
        workflow="coding",
        idempotency_key="legacy-wf-key",
        store=store,
    )
    assert dup["task_id"] == submitted["task_id"]


def test_snapshot_and_controlled_commit_roundtrip(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
    baseline = git("rev-parse", "HEAD", cwd=repo)
    snapshot = task_git.snapshot_repo(repo)
    assert snapshot.head == baseline
    assert [c["path"] for c in snapshot.changes] == ["src/a.py"]
    # a competing edit invalidates the commit
    intent = task_git.controlled_commit(
        repo,
        expected_head=snapshot.head,
        expected_candidate_tree=snapshot.candidate_tree,
        expected_changes=snapshot.changes,
        message_path=tmp_path / "msg.txt",
        commit_label="t",
    )
    (tmp_path / "msg.txt").write_text("add feature\n\nbody\n", encoding="utf-8")
    record = task_git.execute_commit(repo, intent, tmp_path / "msg.txt")
    assert record["parent"] == baseline
    assert git("status", "--porcelain", cwd=repo) == ""
    task_git.finalize_repo_check(
        repo, baseline_head=baseline, recorded_head=record["head"],
        candidate_tree=snapshot.candidate_tree,
    )
    # drift after snapshot is rejected by the precondition check
    (repo / "src" / "b.py").write_text("VALUE = 2\n", encoding="utf-8")
    with pytest.raises(SnowError) as err:
        task_git.controlled_commit(
            repo,
            expected_head=snapshot.head,
            expected_candidate_tree=snapshot.candidate_tree,
            expected_changes=snapshot.changes,
            message_path=tmp_path / "msg.txt",
            commit_label="t",
        )
    assert err.value.code == "commit_precondition_failed"


def test_crash_recovery_matches_unique_commit(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    (repo / "f.txt").write_text("v1\n", encoding="utf-8")
    snapshot = task_git.snapshot_repo(repo)
    intent = task_git.controlled_commit(
        repo, expected_head=snapshot.head,
        expected_candidate_tree=snapshot.candidate_tree,
        expected_changes=snapshot.changes,
        message_path=tmp_path / "m.txt", commit_label="t",
    )
    (tmp_path / "m.txt").write_text("msg\n", encoding="utf-8")
    record = task_git.execute_commit(repo, intent, tmp_path / "m.txt")
    matches = task_git.find_matching_commit(
        repo, intent["parent"], intent["candidate_tree"]
    )
    assert matches == [record["head"]]


# ---- adapter probing ----------------------------------------------------------------


def test_targets_probe_with_fake_codex(snow_config: Path, fake_codex_bin: Path) -> None:
    result = probe_target("codex")
    assert result.available
    names = [c["name"] for c in result.checks]
    assert "binary" in names and "version" in names and "login" in names


def _capture_spawn(monkeypatch: pytest.MonkeyPatch, adapter_cls: type) -> list[list[str]]:
    captured: list[list[str]] = []

    def fake_spawn(self, argv, spec):  # noqa: ANN001
        captured.append(list(argv))

        class _Proc:
            pid = None
            session_id = None
            events = None
            stderr_tail = ""
            exit_code = 0

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

            def stop(self, *, grace_s=10.0):
                return None

            def group_alive(self):
                return False

            def join(self, timeout=5.0):
                return None

        return _Proc()

    monkeypatch.setattr(adapter_cls, "_spawn", fake_spawn)
    return captured


def test_codex_start_argv_bypasses_sandbox(
    fake_codex_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Delegated Codex must not use workspace-write; match human full access."""
    from snow_agent.adapters.codex import CodexAdapter
    from snow_agent.core.agent_adapters import AgentStartSpec

    captured = _capture_spawn(monkeypatch, CodexAdapter)
    adapter = CodexAdapter(binary=str(fake_codex_bin / "codex"))
    spec = AgentStartSpec(
        cwd=tmp_path / "project",
        task_dir=tmp_path / "task",
        prompt="do work",
        env={},
    )
    adapter.start(spec)
    assert len(captured) == 1
    argv = captured[0]
    assert "--dangerously-bypass-approvals-and-sandbox" in argv
    assert "--skip-git-repo-check" in argv
    assert "--trust" not in argv
    assert "workspace-write" not in argv
    assert "--sandbox" not in argv
    assert argv[argv.index("-C") + 1] == str(spec.cwd)
    assert argv[argv.index("--add-dir") + 1] == str(spec.task_dir)

    adapter.resume("sess-1", spec)
    resume_argv = captured[1]
    assert resume_argv[1:4] == ["exec", "resume", "sess-1"]
    assert "--skip-git-repo-check" in resume_argv
    assert "--trust" not in resume_argv
    assert "--sandbox" not in resume_argv
    assert "--dangerously-bypass-approvals-and-sandbox" not in resume_argv


def _spawn_codex_script(code: str):
    from snow_agent.adapters.codex import CodexProcess

    proc = pp.spawn_managed(
        [sys.executable, "-c", code],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return CodexProcess(proc, argv_label="codex")


def test_codex_process_detects_not_trusted_directory_error() -> None:
    proc = _spawn_codex_script(
        "import sys;"
        "sys.stderr.write('private-secret-line\\n"
        "Not inside a trusted directory and --skip-git-repo-check was not specified.\\n');"
        "sys.exit(1)"
    )
    assert proc.wait(timeout=5) == 1
    assert proc.startup_error is not None
    assert proc.startup_error.code == "workspace_trust_required"
    assert "private-secret-line" not in proc.startup_error.message


def test_codex_process_detects_explicitly_untrusted_project_error() -> None:
    proc = _spawn_codex_script(
        "import sys;"
        "sys.stderr.write('private-secret-line\\n"
        "Error: /repo is marked as untrusted. Update its trust setting first.\\n');"
        "sys.exit(1)"
    )
    assert proc.wait(timeout=5) == 1
    assert proc.startup_error is not None
    assert proc.startup_error.code == "workspace_trust_required"
    assert "private-secret-line" not in proc.startup_error.message


def test_codex_process_ignores_benign_untrusted_local_config_warning() -> None:
    proc = _spawn_codex_script(
        "import json, sys;"
        "sys.stderr.write('warning: Untrusted project-local configuration is disabled\\n');"
        "sys.stdout.write(json.dumps({'type': 'thread.started', 'thread_id': 'thr-1'}) + '\\n');"
        "sys.stdout.write(json.dumps({'type': 'turn.completed'}) + '\\n');"
        "sys.exit(0)"
    )
    assert proc.wait(timeout=5) == 0
    assert proc.session_id == "thr-1"
    assert proc.startup_error is None


def test_codex_process_ignores_trust_text_inside_jsonl_events() -> None:
    proc = _spawn_codex_script(
        "import json, sys;"
        "sys.stdout.write(json.dumps({'type': 'thread.started', 'thread_id': 'thr-2'}) + '\\n');"
        "sys.stdout.write(json.dumps({'type': 'item.completed', 'text': "
        "'Not inside a trusted directory / Do you trust the contents of this directory?'})"
        " + '\\n');"
        "sys.stdout.write(json.dumps({'type': 'turn.completed'}) + '\\n');"
        "sys.exit(0)"
    )
    assert proc.wait(timeout=5) == 0
    assert proc.session_id == "thr-2"
    assert proc.startup_error is None


def test_codex_process_kills_hanging_interactive_trust_prompt() -> None:
    import time

    started = time.monotonic()
    proc = _spawn_codex_script(
        "import sys, time;"
        "sys.stderr.write('private-secret\\nDo you trust the \\x1b[1mcontents\\x1b[0m "
        "of this directory?');"
        "sys.stderr.flush();"
        "time.sleep(60)"
    )
    rc = proc.wait(timeout=5)
    elapsed = time.monotonic() - started
    assert rc is not None
    assert elapsed < 4.0
    assert proc.startup_error is not None
    assert proc.startup_error.code == "workspace_trust_required"
    assert "private-secret" not in proc.startup_error.message


def test_workspace_trust_next_steps_by_agent() -> None:
    from snow_agent.core.task_queries import _next_steps

    base = {
        "task_id": "t-1234",
        "project_key": "/tmp/my-repo",
        "state": "paused",
        "blocked_reason": "workspace_trust_required",
    }
    for agent in ("cursor", "grok", "grok-build"):
        steps = _next_steps({**base, "agent": agent}, None, None)
        assert len(steps) == 1
        assert "Grok Build (grok) or Cursor Agent (cursor-agent)" in steps[0]
        assert "/tmp/my-repo" in steps[0]
        assert "snow-agent task resume t-1234" in steps[0]

    codex_steps = _next_steps({**base, "agent": "codex"}, None, None)
    assert len(codex_steps) == 1
    assert "trust_level in ~/.codex/config.toml" in codex_steps[0]
    assert "Codex (codex)" in codex_steps[0]
    assert "/tmp/my-repo" in codex_steps[0]
    assert "snow-agent task resume t-1234" in codex_steps[0]

    other_steps = _next_steps({**base, "agent": "claude-code"}, None, None)
    assert len(other_steps) == 1
    assert "open claude-code in /tmp/my-repo" in other_steps[0]
    assert "confirm directory trust" in other_steps[0]
    assert "snow-agent task resume t-1234" in other_steps[0]


def test_other_agents_start_argv_full_permissions(
    fake_opencode_bin: Path,
    fake_claude_bin: Path,
    fake_agy_bin: Path,
    fake_zcode_bin: Path,
    fake_cursor_bin: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every delivered target must launch with its full-access / no-ask flag."""
    from snow_agent.adapters.antigravity import AntigravityAdapter
    from snow_agent.adapters.claude_code import ClaudeCodeAdapter
    from snow_agent.adapters.cursor import CursorAdapter
    from snow_agent.adapters.opencode import OpenCodeAdapter
    from snow_agent.adapters.zcode import ZCodeAdapter
    from snow_agent.core.agent_adapters import AgentStartSpec

    spec = AgentStartSpec(
        cwd=tmp_path / "project",
        task_dir=tmp_path / "task",
        prompt="do work",
        env={},
        attach=tmp_path / "plan.md",
    )
    (tmp_path / "plan.md").write_text("# plan\n", encoding="utf-8")

    import os

    cjs = os.environ["SNOW_ZCODE_CJS_PATH"]
    cases = [
        (OpenCodeAdapter(binary=str(fake_opencode_bin / "opencode")), ("--auto",)),
        (
            ClaudeCodeAdapter(binary=str(fake_claude_bin / "claude")),
            ("--permission-mode", "bypassPermissions"),
        ),
        (
            AntigravityAdapter(binary=str(fake_agy_bin / "agy")),
            ("--dangerously-skip-permissions",),
        ),
        (
            ZCodeAdapter(node=str(fake_zcode_bin / "node"), cjs_path=cjs),
            ("--mode", "yolo"),
        ),
        (
            CursorAdapter(binary=str(fake_cursor_bin / "cursor-agent")),
            ("--force", "--trust"),
        ),
    ]
    for adapter, required in cases:
        captured = _capture_spawn(monkeypatch, type(adapter))
        adapter.start(spec)
        assert captured, type(adapter).__name__
        argv = captured[0]
        for flag in required:
            assert flag in argv, f"{type(adapter).__name__} missing {flag} in {argv}"


def test_targets_probe_unknown_agent() -> None:
    result = probe_target("not-a-real-agent")
    assert not result.available
    assert "no adapter" in (result.unavailable_reason or "")


def _api_calls(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_opencode_stop_interrupts_the_native_session_once_the_group_is_gone(
    fake_opencode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2.x keeps the turn in a background service; a dead group is no proof it stopped.

    The ``run`` client forwards SIGTERM as an interrupt, but one killed without
    handling the signal leaves the turn running, so the stop interrupts the
    session again after the process group is gone.
    """
    from snow_agent.adapters import opencode

    log = tmp_path / "api-log.jsonl"
    monkeypatch.setenv("SNOW_FAKE_OPENCODE_API_LOG", str(log))
    child = pp.spawn_managed(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        process = opencode.OpenCodeProcess(
            child, argv_label="sleep", stop_sequence=opencode.STOP_SEQUENCE
        )
        process.session_id = "ses_fake-orphaned"
        process.stop()
        assert process.poll() is not None
    finally:
        if child.poll() is None:  # never leak the group when the stop failed
            child.kill()
            child.wait()
    assert _api_calls(log) == [
        {"operation": "session.interrupt", "sessionID": "ses_fake-orphaned"}
    ]


def test_settle_session_needs_a_session_and_an_out_of_process_target(
    fake_opencode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "api-log.jsonl"
    monkeypatch.setenv("SNOW_FAKE_OPENCODE_API_LOG", str(log))
    agent_adapters.settle_session("opencode", None)
    agent_adapters.settle_session("codex", "sess-1")  # owns its turn in the group
    agent_adapters.settle_session("not-registered", "ses_1")
    assert _api_calls(log) == []


def _task_with_session(snow_config: Path, tmp_path: Path) -> tuple[TaskStore, dict]:
    store = TaskStore()
    store.init()
    repo = make_repo(tmp_path / "repo")
    task = delegation.submit_task(
        cwd=str(repo),
        agent="opencode",
        input_text="plan",
        idempotency_key="unit-settle",
        store=store,
    )
    store.update_task(task["task_id"], session_id="ses_fake-taken-over")
    return store, task


@pytest.mark.parametrize("state", ["paused", "blocked"])
def test_stop_task_agents_leaves_a_released_tasks_session_alone(
    snow_config: Path,
    fake_opencode_bin: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    """Nothing is running: the session may have been taken over interactively."""
    log = tmp_path / "api-log.jsonl"
    monkeypatch.setenv("SNOW_FAKE_OPENCODE_API_LOG", str(log))
    store, task = _task_with_session(snow_config, tmp_path)
    if state == "paused":
        store.set_paused(task["task_id"], "paused_by_user", {"stage": task["stage"]})
    else:
        store.set_blocked(task["task_id"], "worktree_not_clean", {})
    task_stop.stop_task_agents(store, store.get_task(task["task_id"]))
    assert _api_calls(log) == []


@pytest.mark.parametrize("state", ["running", "queued"])
def test_stop_task_agents_settles_a_task_snow_still_schedules(
    snow_config: Path,
    fake_opencode_bin: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    """A hard-killed client leaves no group to signal; its turn may still run."""
    log = tmp_path / "api-log.jsonl"
    monkeypatch.setenv("SNOW_FAKE_OPENCODE_API_LOG", str(log))
    store, task = _task_with_session(snow_config, tmp_path)
    store.update_task(task["task_id"], state=state)
    task_stop.stop_task_agents(store, store.get_task(task["task_id"]))
    assert _api_calls(log) == [
        {"operation": "session.interrupt", "sessionID": "ses_fake-taken-over"}
    ]


def test_stop_task_agents_settles_when_the_worker_asks(
    snow_config: Path, fake_opencode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live worker has just stopped the round it owned, even if no group is left."""
    log = tmp_path / "api-log.jsonl"
    monkeypatch.setenv("SNOW_FAKE_OPENCODE_API_LOG", str(log))
    store, task = _task_with_session(snow_config, tmp_path)
    store.set_paused(task["task_id"], "paused_by_user", {"stage": task["stage"]})
    task_stop.stop_task_agents(store, store.get_task(task["task_id"]), settle=True)
    assert _api_calls(log) == [
        {"operation": "session.interrupt", "sessionID": "ses_fake-taken-over"}
    ]


def test_stop_task_agents_settles_after_signalling_a_live_group(
    snow_config: Path, fake_opencode_bin: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client killed by the signal ladder can leave its turn in the service."""
    from snow_agent.core.util import process_start_time

    log = tmp_path / "api-log.jsonl"
    monkeypatch.setenv("SNOW_FAKE_OPENCODE_API_LOG", str(log))
    store, task = _task_with_session(snow_config, tmp_path)
    child = pp.spawn_managed(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL,
    )
    try:
        attempt = store.create_attempt(task["task_id"], "implement", "round")
        store.update_attempt(
            attempt["attempt_id"],
            agent_pid=child.pid,
            agent_started_at=process_start_time(child.pid),
        )
        task_stop.stop_task_agents(store, store.get_task(task["task_id"]))
        assert child.poll() is not None
    finally:
        if child.poll() is None:  # never leak the group when the stop failed
            child.kill()
            child.wait()
    assert _api_calls(log) == [
        {"operation": "session.interrupt", "sessionID": "ses_fake-taken-over"}
    ]


def test_native_viewer_names_the_targets_own_session_command() -> None:
    command, hint = agent_adapters.native_viewer("opencode", "ses_1")
    assert command == "opencode session export ses_1"
    assert "opencode export <session-id>" in hint  # the form releases before 2.x take


# ---- transport RPC --------------------------------------------------------------------


def test_rpc_submit_requires_daemon(snow_config: Path, fake_codex_bin: Path) -> None:
    response = task_transport.dispatch_rpc_request(
        {
            "schema_version": 1,
            "op": "submit",
            "request_id": "req-1",
            "params": {"cwd": "/definitely/missing", "agent": "codex", "task_text": "x"},
        },
        allowed_ops=task_transport.REMOTE_OPS,
    )
    assert response["ok"] is False
    assert response["error"]["code"] == "daemon_not_running"


def test_rpc_invalid_request() -> None:
    response = task_transport.dispatch_rpc_request(
        "not json", allowed_ops=task_transport.REMOTE_OPS
    )
    assert response["ok"] is False
    assert response["error"]["code"] == "rpc_request_invalid"


# ---- CLI wiring ------------------------------------------------------------------------


def test_cli_declared_commands_help(snow_config: Path, capsys: pytest.CaptureFixture) -> None:
    for path in (
        ("delegate",), ("delegate", "submit"), ("delegate", "targets"),
        ("task",), ("task", "list"), ("task", "show"), ("task", "cancel"),
        ("task", "append"), ("task", "pause"), ("task", "delete"), ("task", "resume"),
        ("task", "report"), ("daemon",), ("daemon", "start"),
        ("daemon", "stop"), ("daemon", "status"),
    ):
        assert run_cli([*path, "--help"]) == 0
        capsys.readouterr()
    assert run_cli(["help", "delegate", "submit", "--format", "json"]) == 0
    capabilities = json.loads(capsys.readouterr().out)
    assert capabilities["path"] == ["delegate", "submit"]


def test_cli_planned_commands_rejected(
    snow_config: Path, capsys: pytest.CaptureFixture
) -> None:
    assert run_cli(["mcp"]) == 1
    assert "not_available" in capsys.readouterr().err


def test_cli_task_report_without_socket_does_not_need_task_env(
    snow_config: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.delenv("SNOW_TASK_SOCKET", raising=False)
    monkeypatch.delenv("SNOW_REPORT_TOKEN", raising=False)
    monkeypatch.delenv("SNOW_ATTEMPT_ID", raising=False)
    assert (
        run_cli(
            [
                "task", "report", "t-0" * 8, "--stage", "implemented",
                "--summary", "done",
            ]
        )
        == 1
    )
    err = capsys.readouterr().err
    assert "report_env_missing" not in err
    assert "task_not_found" in err


def test_cli_task_report_bad_stage(
    snow_config: Path, capsys: pytest.CaptureFixture
) -> None:
    assert (
        run_cli(
            [
                "task", "report", "t-0" * 8, "--stage", "finalized",
                "--evidence-file", "/tmp/e.json",
            ]
        )
        == 1
    )
    assert "invalid_stage" in capsys.readouterr().err


def test_submit_unsupported_workflow_and_agent(snow_config: Path, tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    with pytest.raises(SnowError) as err:
        delegation.submit_task(
            cwd=str(repo), agent="codex", input_text="plan", workflow="custom-flow"
        )
    assert err.value.code == "unsupported_workflow"
    assert "free" in err.value.next_steps[1]


def test_free_workflow_recovery_never_selects_commit(
    snow_config: Path, tmp_path: Path
) -> None:
    repo = make_repo(tmp_path / "repo")
    store = TaskStore()
    store.init()
    task = delegation.submit_task(
        cwd=str(repo),
        agent="codex",
        input_text="check each repo branch and write TEST-REPORT.md",
        workflow="free",
        idempotency_key="free-1",
        store=store,
    )
    assert task["workflow"] == "free"
    store.update_task(task["task_id"], state="running", stage="implement")
    decision = delegation.verify_task(store.get_task(task["task_id"]), store=store)
    assert decision["action"] == "requeue"
    assert decision["stage"] == "implement"
    store.update_task(task["task_id"], stage="commit")
    parked = delegation.verify_task(store.get_task(task["task_id"]), store=store)
    assert parked["stage"] == "finalize"
    assert parked["stage"] != "commit"
    with pytest.raises(SnowError) as err:
        delegation.submit_task(cwd=str(repo), agent="not-a-real-agent", input_text="plan")
    assert err.value.code == "unknown_agent"
    with pytest.raises(SnowError) as err:
        delegation.submit_task(cwd=str(tmp_path / "missing"), agent="codex", input_text="plan")
    assert err.value.code == "invalid_cwd"


def test_cancel_resume_state_rules(snow_config: Path, tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    store = TaskStore()
    store.init()
    task = delegation.submit_task(
        cwd=str(repo), agent="codex", input_text="plan", idempotency_key="k", store=store
    )
    task_id = task["task_id"]
    result = delegation.cancel_task(task_id, store=store)
    assert result["cancelled_now"] is True
    # repeated cancel is idempotent (a lost response can be retried)
    again = delegation.cancel_task(task_id, store=store)
    assert again["cancelled_now"] is False
    with pytest.raises(SnowError) as err:
        delegation.resume_task(task_id, store=store)
    assert err.value.code == "invalid_task_state"
    with pytest.raises(SnowError) as err:
        delegation.pause_task(task_id, store=store)
    assert err.value.code == "invalid_task_state"
    # terminal tasks delete directly; a repeated delete reports deleted=false
    assert delegation.delete_task(task_id, store=store)["deleted"] is True
    assert delegation.delete_task(task_id, store=store)["deleted"] is False


def test_read_plan_input_exclusive_options() -> None:
    from snow_agent.core.services import read_plan_input

    with pytest.raises(SnowError):
        read_plan_input(file=None, task=None)
    with pytest.raises(SnowError):
        read_plan_input(file="a.md", task="text")


def test_cli_invocation_dev_checkout_pins_interpreter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dev checkouts pin the running interpreter even when a shim is on PATH.

    Report commands must run the same dev code as the daemon; a released
    global shim on PATH would report into it with foreign schema handling.
    """
    monkeypatch.setattr(task_contract, "dev_checkout", lambda: True)
    monkeypatch.setattr(task_contract.shutil, "which", lambda name: "/usr/local/bin/snow-agent")
    assert delegation.cli_invocation() == [sys.executable, "-m", "snow_agent"]


def test_cli_invocation_released_install_uses_global_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Released installs reference the bare ``snow-agent`` command.

    The agent process inherits the worker's PATH, so the bare name resolves
    to the same global entry; prompts stay portable across machines.
    """
    monkeypatch.setattr(task_contract, "dev_checkout", lambda: False)
    monkeypatch.setattr(task_contract.shutil, "which", lambda name: "/usr/local/bin/snow-agent")
    assert delegation.cli_invocation() == ["snow-agent"]
    monkeypatch.setattr(task_contract.shutil, "which", lambda name: None)
    assert delegation.cli_invocation() == [sys.executable, "-m", "snow_agent"]


def test_dev_checkout_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Editable installs are dev checkouts; wheel installs are releases."""

    class FakeDist:
        def __init__(self, direct_url: str | None) -> None:
            self._direct_url = direct_url

        def read_text(self, name: str) -> str | None:
            return self._direct_url

    monkeypatch.setattr(
        task_contract.importlib.metadata,
        "distribution",
        lambda name: FakeDist(
            '{"dir_info": {"editable": true}, "url": "file:///repo/snow-agent"}'
        ),
    )
    assert delegation.dev_checkout() is True
    monkeypatch.setattr(
        task_contract.importlib.metadata,
        "distribution",
        lambda name: FakeDist(None),
    )
    assert delegation.dev_checkout() is False
    monkeypatch.setattr(
        task_contract.importlib.metadata,
        "distribution",
        lambda name: FakeDist('{"dir_info": {"editable": false}, "url": "file:///repo"}'),
    )
    assert delegation.dev_checkout() is False

    def raise_missing(name: str) -> None:
        raise task_contract.importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(task_contract.importlib.metadata, "distribution", raise_missing)
    assert delegation.dev_checkout() is True


@pytest.mark.parametrize("leader_start, expected", [(None, True), ("recycled-pid", False)])
def test_recovery_observes_remaining_group_without_adopting_recycled_pid(
    snow_config, monkeypatch, leader_start, expected,
):
    store = TaskStore()
    store.init()
    task = store.create_task(
        project_key="/p", agent="codex", workflow="coding", input_path="i",
        input_sha256="a", idempotency_key="identity", fingerprint="identity",
    )
    store.set_stage(task["task_id"], "implement")
    attempt = store.create_attempt(task["task_id"], "implement", "start")
    store.update_attempt(attempt["attempt_id"], agent_pid=1234, agent_started_at="original")
    monkeypatch.setattr(delegation, "process_alive", lambda *args: False)
    monkeypatch.setattr(delegation, "process_start_time", lambda pid: leader_start)
    monkeypatch.setattr(delegation, "group_alive", lambda pid: True)
    _, alive = delegation.attempt_agent_alive(store, store.get_task(task["task_id"]))
    assert alive is expected


# ---- CLI pagination / pause / delete rendering -----------------------------------


def test_cli_task_list_pagination_text_and_json(
    snow_config: Path, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    repo = make_repo(tmp_path / "repo")
    store = TaskStore()
    store.init()
    for i in range(3):
        delegation.submit_task(
            cwd=str(repo), agent="codex", input_text=f"plan {i}",
            idempotency_key=f"cli-page-{i}", store=store,
        )
    assert run_cli(["task", "list", "--limit", "2", "--cwd", str(repo), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert len(payload["tasks"]) == 2
    assert payload["pagination"]["has_more"] is True
    cursor = payload["pagination"]["next_cursor"]

    # the first page's text output carries the full next-page command
    assert run_cli(["task", "list", "--limit", "2"]) == 0
    text = capsys.readouterr().out
    assert "next: snow-agent task list --cursor" in text
    argv = ["task", "list", "--limit", "2", "--cursor", cursor, "--cwd", str(repo), "--json"]
    assert run_cli(argv) == 0
    follow = json.loads(capsys.readouterr().out)
    assert len(follow["tasks"]) == 1
    assert follow["pagination"]["has_more"] is False
    # a cursor cannot be replayed under a different view
    assert run_cli(["task", "list", "--cursor", cursor, "--type", "history"]) == 1
    assert "invalid_cursor" in capsys.readouterr().err

    # invalid limits and cursors are structured parameter errors
    assert run_cli(["task", "list", "--limit", "0"]) == 1
    assert "invalid_option_value" in capsys.readouterr().err
    assert run_cli(["task", "list", "--cursor", "bogus"]) == 1
    assert "invalid_cursor" in capsys.readouterr().err


def test_cli_task_list_rows_ordinals_times_and_plan(
    snow_config: Path, tmp_path: Path, capsys: pytest.CaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # the daemon guard is a scheduling concern covered by the loop tests; the
    # submission persistence under test happens in-process
    monkeypatch.setattr(task_transport, "_require_daemon", lambda store: None)
    repo = make_repo(tmp_path / "repo")
    plan_file = tmp_path / "plans" / "B.md"
    plan_file.parent.mkdir(parents=True)
    plan_file.write_text("plan B", encoding="utf-8")
    assert run_cli(["delegate", "submit", "--cwd", str(repo), "--agent", "codex",
                    "--title", "Implement plan B", "--file", str(plan_file),
                    "--idempotency-key", "row-file", "--json"]) == 0
    submitted = json.loads(capsys.readouterr().out)
    file_task = submitted["task_id"]
    # the caller's --file path string is persisted as typed; a fresh task has
    # neither started nor ended
    assert submitted["source_path"] == str(plan_file)
    assert submitted["title"] == "Implement plan B"
    assert submitted["started_at"] is None and submitted["terminal_at"] is None

    assert run_cli(["delegate", "submit", "--cwd", str(repo), "--agent", "codex",
                    "--title", "Inline check", "--task", "inline text",
                    "--idempotency-key", "row-inline", "--json"]) == 0
    inline = json.loads(capsys.readouterr().out)
    assert inline["source_path"] is None
    assert inline["title"] == "Inline check"

    # first execution start survives a retry cycle (requeue + claim again)
    store = TaskStore()
    store.init()
    assert store.claim_task(file_task, 4321, "recycled-pid")
    first = store.get_task(file_task)["started_at"]
    store.requeue_task(file_task)
    assert store.claim_task(file_task, 4322, "recycled-pid")
    assert store.get_task(file_task)["started_at"] == first

    assert run_cli(["task", "list", "--cwd", str(repo), "--json"]) == 0
    listing = json.loads(capsys.readouterr().out)
    assert listing["pagination"]["limit"] == 10  # default page size kept
    rows = {t["task_id"]: t for t in listing["tasks"]}
    assert rows[file_task]["started_at"] == first
    assert rows[file_task]["terminal_at"] is None
    assert rows[file_task]["title"] == "Implement plan B"
    assert rows[inline["task_id"]]["source_path"] is None

    # text cards: per-page ordinal, fixed-width badge, aligned metadata, plan path
    assert run_cli(["task", "list", "--cwd", str(repo)]) == 0
    text = capsys.readouterr().out
    cards = _task_cards(text)
    assert [card["ordinal"] for card in cards] == ["01", "02"]
    started_card = next(card for card in cards if file_task in card["meta"])
    # the claimed task shows the running badge; the title column starts at col 19
    assert started_card["head"] == "  01  [running]    Implement plan B"
    assert re.search(r"preflight · \d{2}-\d{2} \d{2}:\d{2} → …$", started_card["meta"])
    assert started_card["plan"] == f"{' ' * 19}↳ {plan_file}"
    assert not re.search(r"start: ", text) and not re.search(r"end: ", text)
    assert "pos" not in text
    inline_card = next(card for card in cards if inline["task_id"] in card["meta"])
    assert inline_card["head"] == "  02  [queued]     Inline check"
    assert inline_card["meta"] == f"{' ' * 19}{inline['task_id']} · codex"
    assert inline_card["plan"] is None  # inline submissions print no plan line

    # terminal: the end appears in the history view and the start is untouched
    store.mark_terminal(file_task, "completed")
    assert run_cli(["task", "list", "--cwd", str(repo), "--type", "history"]) == 0
    done_cards = _task_cards(capsys.readouterr().out)
    done_card = next(card for card in done_cards if file_task in card["meta"])
    assert done_card["head"] == "  01  [completed]  Implement plan B"
    assert "finalize" not in done_card["meta"]  # completed drops the stage
    # same-day window with the sub-minute duration rendered coarsely
    assert re.search(r"\d{2}-\d{2} \d{2}:\d{2} → \d{2}:\d{2} \(<1m\)$", done_card["meta"])
    # the completed task left the queue view
    assert run_cli(["task", "list", "--cwd", str(repo)]) == 0
    assert file_task not in capsys.readouterr().out

    # show text: title, plan path and times for both kinds of submission
    assert run_cli(["task", "show", file_task]) == 0
    show_text = capsys.readouterr().out
    assert "title: Implement plan B" in show_text
    assert f"plan: {plan_file}" in show_text
    assert "start: --" not in show_text and "end: --" not in show_text
    assert run_cli(["task", "show", inline["task_id"]]) == 0
    show_text = capsys.readouterr().out
    assert "title: Inline check" in show_text
    assert "plan: --" in show_text and "start: --" in show_text


def test_cli_task_list_ordinal_restarts_per_page(
    snow_config: Path, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    repo = make_repo(tmp_path / "repo")
    store = TaskStore()
    store.init()
    for i in range(3):
        delegation.submit_task(
            cwd=str(repo), agent="codex", input_text=f"plan {i}",
            idempotency_key=f"ordinal-{i}", store=store,
        )
    argv = ["task", "list", "--limit", "2", "--cwd", str(repo)]
    assert run_cli(argv) == 0
    text = capsys.readouterr().out
    assert [card["ordinal"] for card in _task_cards(text)] == ["01", "02"]
    # the second page restarts the ordinal at 01
    assert run_cli(argv + ["--json"]) == 0
    cursor = json.loads(capsys.readouterr().out)["pagination"]["next_cursor"]
    assert run_cli(argv + ["--cursor", cursor]) == 0
    text = capsys.readouterr().out
    assert [card["ordinal"] for card in _task_cards(text)] == ["01"]


def test_cli_task_list_view_headers_and_type_errors(
    snow_config: Path, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    repo = make_repo(tmp_path / "repo")
    store = TaskStore()
    store.init()
    delegation.submit_task(
        cwd=str(repo), agent="codex", input_text="plan",
        idempotency_key="view-head", store=store,
    )
    assert run_cli(["task", "list", "--cwd", str(repo)]) == 0
    header_lines = capsys.readouterr().out.splitlines()
    assert header_lines[0].startswith("  QUEUE · 1 task")
    assert header_lines[0].endswith("1 queued")
    assert header_lines[1].startswith("  " + "─" * 50)
    assert run_cli(["task", "list", "--type", "history", "--cwd", str(repo)]) == 0
    out = capsys.readouterr().out
    assert "No tasks on this page." in out  # empty pages print hints, no header
    assert "next: snow-agent task list for the execution queue" in out
    assert run_cli(["task", "list", "--type", "bogus"]) == 1
    assert "invalid_option_value" in capsys.readouterr().err


def test_list_detects_an_executor_that_predates_the_split(
    monkeypatch: pytest.MonkeyPatch, snow_config: Path
) -> None:
    """A pre-split executor ignores --type and answers without the marker."""
    from snow_agent.core import services

    def fake_remote_call(host, op, params):
        assert op == "list" and params["type"] == "queue"
        return {  # an older executor: the old mixed list, no type marker
            "tasks": [],
            "pagination": {"limit": 10, "has_more": False, "next_cursor": None},
        }

    monkeypatch.setattr(services.delegation, "remote_call", fake_remote_call)
    with pytest.raises(SnowError) as err:
        services.list_delegations()
    assert err.value.code == "executor_list_type_unsupported"


def test_cli_history_list_and_show_render(
    snow_config: Path, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    repo = make_repo(tmp_path / "repo")
    store = TaskStore()
    store.init()
    task_id = delegation.submit_task(
        cwd=str(repo), agent="codex", input_text="plan",
        idempotency_key="arch-cli", store=store, source_path="plans/A.md",
    )["task_id"]
    store.claim_task(task_id, 4321, "recycled-pid")
    store.mark_terminal(task_id, "completed")
    for i in range(20):
        fill = delegation.submit_task(
            cwd=str(repo), agent="codex", input_text="fill",
            idempotency_key=f"arch-cli-{i}", store=store,
        )["task_id"]
        store.mark_terminal(fill, "completed")
    task_archive.maintain_retention(store)

    # history merges the hot terminal rows and the archive, newest first:
    # the archived task (oldest seq) is the last page with --limit 20
    assert run_cli(
        ["task", "list", "--type", "history", "--cwd", str(repo), "--limit", "20", "--json"]
    ) == 0
    first = json.loads(capsys.readouterr().out)
    assert len(first["tasks"]) == 20  # the hot rows fill page one
    assert first["tasks"][0]["title"] is None  # the core submission had no title
    cursor = first["pagination"]["next_cursor"]
    assert run_cli(
        ["task", "list", "--type", "history", "--cwd", str(repo), "--cursor", cursor]
    ) == 0
    text = capsys.readouterr().out
    card = next(c for c in _task_cards(text) if task_id in c["meta"])
    assert card["ordinal"] == "01"  # archived rows are ordinal-numbered too
    assert "[archived]" in card["meta"]
    assert card["plan"] is not None and "↳ plans/A.md" in card["plan"]
    assert not re.search(r"start: --", text) and not re.search(r"end: --", text)
    assert card["title"] == "(no title)"  # untitled submission renders the fallback
    assert run_cli(["task", "show", task_id]) == 0
    show_text = capsys.readouterr().out
    assert "plan: plans/A.md" in show_text and "archived: true" in show_text
    assert "title: --" in show_text  # the untitled archived task shows the placeholder
    assert "start: --" not in show_text and "end: --" not in show_text


def test_cli_task_pause_delete_rendering(
    snow_config: Path, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    repo = make_repo(tmp_path / "repo")
    store = TaskStore()
    store.init()
    task = delegation.submit_task(
        cwd=str(repo), agent="codex", input_text="plan", idempotency_key="cli-stop", store=store
    )
    task_id = task["task_id"]
    assert run_cli(["task", "pause", task_id]) == 0
    out = capsys.readouterr().out
    assert "paused" in out and "task resume" in out
    assert run_cli(["task", "delete", task_id]) == 0
    assert "deleted" in capsys.readouterr().out
    # repeated delete is a success with deleted=false
    assert run_cli(["task", "delete", task_id, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["deleted"] is False


def test_env_float_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SNOW_TEST_FLOAT", raising=False)
    assert delegation.env_float("SNOW_TEST_FLOAT", 10.0) == 10.0
    monkeypatch.setenv("SNOW_TEST_FLOAT", "1.5")
    assert delegation.env_float("SNOW_TEST_FLOAT", 10.0) == 1.5
    monkeypatch.setenv("SNOW_TEST_FLOAT", "0")
    assert delegation.env_float("SNOW_TEST_FLOAT", 10.0) == 10.0
    monkeypatch.setenv("SNOW_TEST_FLOAT", "-2")
    assert delegation.env_float("SNOW_TEST_FLOAT", 10.0) == 10.0
    monkeypatch.setenv("SNOW_TEST_FLOAT", "not-a-float")
    assert delegation.env_float("SNOW_TEST_FLOAT", 10.0) == 10.0


# ---- task title ----------------------------------------------------------------


def test_task_title_normalization_and_validation(snow_config: Path) -> None:
    normalize = delegation.normalize_task_title
    assert normalize(None) is None  # internal/legacy callers keep the value
    assert normalize("  Fix\tthe  login\n bug ") == "Fix the login bug"
    mixed = "修复" + "a" * 47  # 49 characters of mixed CJK and ASCII
    assert len(mixed) == delegation.MAX_TITLE_LENGTH
    assert normalize(mixed) == mixed
    with pytest.raises(SnowError) as err:
        normalize(mixed + "x")  # 50 characters
    assert err.value.code == "invalid_task_title"
    with pytest.raises(SnowError) as err:
        normalize("   \n\t  ")
    assert err.value.code == "invalid_task_title"
    with pytest.raises(SnowError) as err:
        normalize("第一行\n第二行" + "x" * 46)  # folds to exactly 50 characters
    assert err.value.code == "invalid_task_title"
    folded = "修复\t登录\n失败  并  补  测"
    assert normalize(folded) == "修复 登录 失败 并 补 测"


def test_submit_persists_title_and_keeps_legacy_fingerprint(
    snow_config: Path, tmp_path: Path
) -> None:
    repo = make_repo(tmp_path / "repo")
    store = TaskStore()
    store.init()
    titled = delegation.submit_task(
        cwd=str(repo), agent="codex", input_text="plan",
        title="  Implement  the\nlogin fix  ", idempotency_key="title-1", store=store,
    )
    assert titled["title"] == "Implement the login fix"  # normalized before persisting
    row = store.request_for_key("title-1")
    # the pre-title fingerprint material stays byte-identical for untitled tasks
    input_sha = delegation.sha256_hex(b"plan")
    legacy = delegation.sha256_hex(
        "\x00".join((str(repo), "codex", "coding", input_sha, "")).encode("utf-8")
    )
    untitled = delegation.submit_task(
        cwd=str(repo), agent="codex", input_text="plan",
        idempotency_key="title-legacy", store=store,
    )
    assert untitled["title"] is None
    assert store.request_for_key("title-legacy")["fingerprint"] == legacy

    # same key + same title deduplicates, any difference conflicts
    dup = delegation.submit_task(
        cwd=str(repo), agent="codex", input_text="plan",
        title="Implement the login fix", idempotency_key="title-1", store=store,
    )
    assert dup["task_id"] == titled["task_id"]
    with pytest.raises(SnowError) as err:
        delegation.submit_task(
            cwd=str(repo), agent="codex", input_text="plan",
            title="A different title", idempotency_key="title-1", store=store,
        )
    assert err.value.code == "idempotency_conflict"
    with pytest.raises(SnowError) as err:
        delegation.submit_task(
            cwd=str(repo), agent="codex", input_text="plan",
            idempotency_key="title-1", store=store,
        )
    assert err.value.code == "idempotency_conflict"
    assert row["fingerprint"] != legacy  # a titled submission fingerprints the title


def test_submit_title_validation_errors(
    snow_config: Path, tmp_path: Path, capsys: pytest.CaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(task_transport, "_require_daemon", lambda store: None)
    repo = make_repo(tmp_path / "repo")
    plan = tmp_path / "plan.md"
    plan.write_text("plan", encoding="utf-8")
    # a missing --title is a structured parameter error before any execution
    assert run_cli(["delegate", "submit", "--cwd", str(repo), "--agent", "codex",
                    "--file", str(plan), "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"]["code"] == "missing_required_option"
    # a 50-character title and a whitespace-only title are core-level errors
    assert run_cli(["delegate", "submit", "--cwd", str(repo), "--agent", "codex",
                    "--title", "x" * 50, "--file", str(plan), "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"]["code"] == "invalid_task_title"
    assert run_cli(["delegate", "submit", "--cwd", str(repo), "--agent", "codex",
                    "--title", "  \n\t ", "--file", str(plan), "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"]["code"] == "invalid_task_title"
    # a whitespace-padded title is accepted after normalization
    assert run_cli(["delegate", "submit", "--cwd", str(repo), "--agent", "codex",
                    "--title", "  Fix the login\tbug \n", "--file", str(plan),
                    "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["title"] == "Fix the login bug"
    assert run_cli(["task", "list", "--cwd", str(repo)]) == 0
    text = capsys.readouterr().out
    card = next(c for c in _task_cards(text) if "Fix the login bug" in c["head"])
    assert card["badge"].strip() == "[queued]"


def test_submit_title_rpc_passthrough_and_legacy_client(
    snow_config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The RPC layer carries the title and accepts callers that predate it."""
    monkeypatch.setattr(task_transport, "_require_daemon", lambda store: None)
    repo = make_repo(tmp_path / "repo")
    with_title = task_transport.local_dispatch(
        "submit",
        {"cwd": str(repo), "agent": "codex", "task_text": "plan",
         "title": "Fix the gateway", "idempotency_key": "rpc-title-1"},
    )
    assert with_title["title"] == "Fix the gateway"
    legacy = task_transport.local_dispatch(
        "submit",
        {"cwd": str(repo), "agent": "codex", "task_text": "plan",
         "idempotency_key": "rpc-title-2"},
    )
    assert legacy["title"] is None  # an old caller without the field is accepted

    from snow_agent.core import services

    captured: dict = {}

    def fake_remote_call(host, op, params):
        captured.update({"host": host, "op": op, "params": params})
        return {"task_id": "t-remote", "state": "queued"}

    monkeypatch.setattr(services.delegation, "remote_call", fake_remote_call)
    services.submit_delegation(
        cwd=str(repo), agent="codex", task="plan", title="Remote title"
    )
    assert captured["op"] == "submit"
    assert captured["params"]["title"] == "Remote title"


# ---- task list card contract -----------------------------------------------------


def _make_card_task(
    store: TaskStore, repo: Path, key: str, *,
    title: str | None = None, state: str = "queued", stage: str = "preflight",
    started_at: str | None = None, terminal_at: str | None = None,
    source_path: str | None = None, agent: str = "codex",
) -> str:
    task = store.create_task(
        project_key=str(repo), agent=agent, workflow="coding",
        input_path="/in.md", input_sha256="a" * 64,
        idempotency_key=key, fingerprint=f"f-{key}", title=title,
    )
    fields: dict[str, object] = {"state": state, "stage": stage}
    if started_at is not None:
        fields["started_at"] = started_at
    if terminal_at is not None:
        fields["terminal_at"] = terminal_at
    if source_path is not None:
        fields["source_path"] = source_path
    store.update_task(task["task_id"], **fields)
    return task["task_id"]


def test_cli_task_list_card_contract(
    snow_config: Path, tmp_path: Path, capsys: pytest.CaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(task_transport, "_require_daemon", lambda store: None)
    repo = make_repo(tmp_path / "repo")
    store = TaskStore()
    store.init()
    ids: dict[str, str] = {}
    ids["queued"] = _make_card_task(store, repo, "card-queued")
    ids["running"] = _make_card_task(
        store, repo, "card-running", title="修复 ZCode 长轮次凭据过期",
        state="running", stage="implement", started_at="2026-11-22T09:24:00+00:00",
    )
    ids["completed"] = _make_card_task(
        store, repo, "card-completed", title="57 minute window",
        state="completed", stage="finalize",
        started_at="2026-11-22T02:00:00+00:00",
        terminal_at="2026-11-22T02:57:00+00:00", source_path="plans/A.md",
    )
    ids["cross"] = _make_card_task(
        store, repo, "card-cross", title="cross day window", state="completed",
        stage="finalize", started_at="2026-11-20T09:00:00+00:00",
        terminal_at="2026-11-21T15:00:00+00:00",
    )
    ids["exact_hour"] = _make_card_task(
        store, repo, "card-exact-hour", title="exact hour", state="completed",
        stage="finalize", started_at="2026-11-22T02:00:00+00:00",
        terminal_at="2026-11-22T03:00:00+00:00",
    )
    ids["hour_minute"] = _make_card_task(
        store, repo, "card-hour-minute", title="hour minute", state="completed",
        stage="finalize", started_at="2026-11-22T02:00:00+00:00",
        terminal_at="2026-11-22T03:24:00+00:00",
    )
    ids["seconds"] = _make_card_task(
        store, repo, "card-seconds", title="seconds duration", state="completed",
        stage="finalize", started_at="2026-11-22T02:00:00+00:00",
        terminal_at="2026-11-22T02:01:30+00:00",
    )
    ids["subminute"] = _make_card_task(
        store, repo, "card-subminute", title="sub minute", state="completed",
        stage="finalize", started_at="2026-11-22T02:00:00+00:00",
        terminal_at="2026-11-22T02:00:42+00:00",
    )
    ids["paused"] = _make_card_task(
        store, repo, "card-paused", state="paused", stage="implement",
        started_at="2026-11-22T02:00:00+00:00",
    )
    ids["blocked"] = _make_card_task(
        store, repo, "card-blocked", state="blocked", stage="commit",
        started_at="2026-11-22T02:00:00+00:00", agent="antigravity",
    )
    ids["unknown"] = _make_card_task(
        store, repo, "card-unknown", state="unknown", stage="implement",
        started_at="2026-11-22T02:00:00+00:00",
    )
    ids["cancelled"] = _make_card_task(
        store, repo, "card-cancelled", state="cancelled", stage="preflight",
        terminal_at="2026-11-22T02:16:00+00:00",
    )
    ids["terminal_only"] = _make_card_task(
        store, repo, "card-terminal-only", state="cancelled", stage="preflight",
        terminal_at="2026-11-22T02:16:00+00:00",
    )
    for i in range(8):  # two-digit ordinals need a page beyond nine cards
        _make_card_task(store, repo, f"card-fill-{i}", title=f"filler task {i}")

    # queue view: 11 cards (3 states + 8 fillers), ordinals & title columns aligned
    assert run_cli(["task", "list", "--cwd", str(repo), "--limit", "20"]) == 0
    text = capsys.readouterr().out
    assert "\x1b[" not in text  # captured output never carries ANSI codes
    lines = text.splitlines()
    assert lines[0].startswith("  QUEUE · 11 tasks")
    assert "1 running · 9 queued · 1 paused" in lines[0]
    assert lines[1].startswith("  " + "─" * 50)
    cards = _task_cards(text)
    assert len(cards) == 11
    assert cards[0]["ordinal"] == "01" and cards[9]["ordinal"] == "10"
    assert all(len(c["badge"]) == 11 for c in cards)  # straight title column

    indent = " " * 19
    running_card = next(c for c in cards if ids["running"] in c["meta"])
    assert running_card["head"] == "  02  [running]    修复 ZCode 长轮次凭据过期"
    assert running_card["meta"].startswith(f"{indent}{ids['running']} · codex · implement · ")
    assert re.search(r"\d{2}-\d{2} \d{2}:\d{2} → …$", running_card["meta"])
    queued_card = next(c for c in cards if ids["queued"] in c["meta"])
    assert queued_card["badge"].strip() == "[queued]"
    assert queued_card["meta"] == f"{indent}{ids['queued']} · codex"  # no stage/time noise
    assert all(c["plan"] is None for c in cards)  # no plan line placeholders
    paused_card = next(c for c in cards if ids["paused"] in c["meta"])
    assert paused_card["badge"].strip() == "[paused]"
    assert "· codex · implement · " in paused_card["meta"]
    assert re.search(r"\d{2}-\d{2} \d{2}:\d{2} → --$", paused_card["meta"])
    assert run_cli(["task", "list", "--cwd", str(repo), "--type", "failed"]) == 0
    failures = capsys.readouterr().out
    assert "FAILED · 2 tasks" in failures and "1 blocked · 1 unknown" in failures
    cards = _task_cards(failures)
    blocked_card = next(c for c in cards if ids["blocked"] in c["meta"])
    assert blocked_card["badge"].strip() == "[blocked]"
    assert "· antigravity · commit · " in blocked_card["meta"]
    unknown_card = next(c for c in cards if ids["unknown"] in c["meta"])
    assert unknown_card["badge"].strip() == "[unknown]"
    assert "· codex · implement · " in unknown_card["meta"]

    # history view: completed/cancelled badges, durations, plan and archive marks
    assert run_cli(["task", "list", "--cwd", str(repo), "--type", "history",
                    "--limit", "20"]) == 0
    text = capsys.readouterr().out
    hlines = text.splitlines()
    assert hlines[0].startswith("  HISTORY · 10 tasks")
    assert "6 completed · 2 cancelled" in hlines[0]
    hcards = _task_cards(text)
    completed_card = next(c for c in hcards if ids["completed"] in c["meta"])
    assert completed_card["badge"] == "[completed]"
    assert "finalize" not in completed_card["meta"]
    assert completed_card["plan"] == f"{indent}↳ plans/A.md"
    assert re.search(r"\d{2}-\d{2} \d{2}:\d{2} → \d{2}:\d{2} \(57m\)$", completed_card["meta"])
    cross_card = next(c for c in hcards if ids["cross"] in c["meta"])
    # 30 hours apart: the two local dates differ whatever the machine zone is
    assert re.search(r"\d{2}-\d{2} \d{2}:\d{2} → \d{2}-\d{2} \d{2}:\d{2} \(30h\)$",
                     cross_card["meta"])
    hour_card = next(c for c in hcards if ids["exact_hour"] in c["meta"])
    assert re.search(r"\(1h\)$", hour_card["meta"])  # zero minutes are omitted
    hm_card = next(c for c in hcards if ids["hour_minute"] in c["meta"])
    assert re.search(r"\(1h24m\)$", hm_card["meta"])
    seconds_card = next(c for c in hcards if ids["seconds"] in c["meta"])
    assert re.search(r"\(1m\)$", seconds_card["meta"])
    subminute_card = next(c for c in hcards if ids["subminute"] in c["meta"])
    assert re.search(r"\(<1m\)$", subminute_card["meta"])
    cancelled_card = next(c for c in hcards if ids["cancelled"] in c["meta"])
    assert cancelled_card["badge"] == "[cancelled]"
    assert "· preflight · -- → " in cancelled_card["meta"]
    assert re.search(r"-- → \d{2}-\d{2} \d{2}:\d{2}$", cancelled_card["meta"])
    untitled = next(c for c in hcards if ids["terminal_only"] in c["meta"])
    assert untitled["title"] == "(no title)"
    assert untitled["plan"] is None

    # the never-started queued card omits the empty time window cleanly
    assert run_cli(["task", "list", "--cwd", str(repo), "--limit", "20"]) == 0
    text = capsys.readouterr().out
    queued_card = next(c for c in _task_cards(text) if ids["queued"] in c["meta"])
    assert queued_card["meta"].endswith(" · codex")


def test_cli_task_list_colors_tty_and_no_color(
    snow_config: Path, tmp_path: Path, capsys: pytest.CaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from snow_agent.cli import task_view

    repo = make_repo(tmp_path / "repo")
    store = TaskStore()
    store.init()
    task_id = _make_card_task(
        store, repo, "color-1", title="Colored card", state="running",
        stage="implement", started_at="2026-11-22T02:00:00+00:00",
        source_path="plans/colored.md",
    )
    _make_card_task(
        store, repo, "color-2", title=None, state="queued", stage="preflight",
    )
    _make_card_task(
        store, repo, "color-3", title="Done card", state="completed",
        stage="finalize", started_at="2026-11-22T02:00:00+00:00",
        terminal_at="2026-11-22T03:00:00+00:00",
    )
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(task_view, "stdout_is_tty", lambda: True)
    assert run_cli(["task", "list", "--cwd", str(repo)]) == 0
    text = capsys.readouterr().out
    assert "\x1b[1mQUEUE\x1b[0m" in text
    assert "\x1b[1mColored card\x1b[0m" in text  # the titled card is bold
    assert "\x1b[2;3m(no title)\x1b[0m" in text  # untitled card is dimmed italic
    assert "\x1b[2m" in text  # ordinal, rule and metadata are dimmed
    assert "\x1b[38;5;146mcodex\x1b[0m" in text  # agent stands out softly from task id
    assert "\x1b[2m↳ plans/colored.md\x1b[0m" in text  # plan path stays recessed
    assert "\x1b[1;38;5;123;48;5;23m  running  \x1b[0m" in text  # running pill
    assert "\x1b[38;5;153;48;5;24m  queued   \x1b[0m" in text  # queued pill
    # Stripping ANSI keeps exact 19-column alignment for both head and metadata
    stripped = re.sub(r"\x1b\[[0-9;]*m", "", text)
    head_line = next(ln for ln in stripped.splitlines() if "Colored card" in ln)
    meta_line = next(ln for ln in stripped.splitlines() if task_id in ln)
    assert head_line.index("Colored card") == 19
    assert meta_line.index(task_id) == 19

    assert run_cli(["task", "list", "--cwd", str(repo), "--type", "history"]) == 0
    text = capsys.readouterr().out
    assert "\x1b[1mHISTORY\x1b[0m" in text
    assert "\x1b[38;5;120;48;5;22m completed \x1b[0m" in text  # completed pill

    # NO_COLOR wins over the TTY detection
    monkeypatch.setenv("NO_COLOR", "1")
    assert run_cli(["task", "list", "--cwd", str(repo)]) == 0
    text = capsys.readouterr().out
    assert "\x1b[" not in text
    assert task_id in text  # the plain text card is still complete

    # a non-tty stdout stays plain even without NO_COLOR
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(task_view, "stdout_is_tty", lambda: False)
    assert run_cli(["task", "list", "--cwd", str(repo)]) == 0
    assert "\x1b[" not in capsys.readouterr().out


def test_cli_task_list_shows_persisted_model_pins(
    snow_config: Path, tmp_path: Path, capsys: pytest.CaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Queue, history and the paired list payload carry existing selection files.

    Text keeps the agent name when the pin is absent or unreadable, and the
    model segment uses the same dim style that disappears under NO_COLOR.
    """
    from snow_agent.cli import task_view
    from snow_agent.core.model_selection import ModelSelection, write_selection

    monkeypatch.setattr(task_transport, "_require_daemon", lambda store: None)
    repo = make_repo(tmp_path / "repo")
    store = TaskStore()
    store.init()
    started = "2026-11-22T09:24:00+00:00"

    both = _make_card_task(store, repo, "pin-both", title="both pins")
    write_selection(
        store.task_dir(both), ModelSelection(model="gpt-6.2-sol", reasoning="high")
    )
    model_only = _make_card_task(store, repo, "pin-model", title="model only")
    write_selection(store.task_dir(model_only), ModelSelection(model="gpt-6.2-sol"))
    tier_only = _make_card_task(store, repo, "pin-tier", title="tier only")
    write_selection(store.task_dir(tier_only), ModelSelection(reasoning="high"))
    fast_only = _make_card_task(store, repo, "pin-fast", title="fast only")
    write_selection(store.task_dir(fast_only), ModelSelection(model="gpt-6.2-sol", fast=True))
    # fast is not a thinking tier; the card shows the model and keeps fast in JSON
    blank = _make_card_task(store, repo, "pin-blank", title="no pin")
    corrupt = _make_card_task(store, repo, "pin-corrupt", title="corrupt pin")
    corrupt_dir = store.task_dir(corrupt)
    corrupt_dir.mkdir(parents=True, exist_ok=True)
    (corrupt_dir / "model-selection.json").write_bytes(b"\xff{")

    zcode = _make_card_task(
        store, repo, "pin-zcode", title="zcode pin", agent="zcode",
        state="running", stage="implement", started_at=started,
    )
    zcode_dir = store.task_dir(zcode)
    zcode_dir.mkdir(parents=True, exist_ok=True)
    (zcode_dir / "zcode-model.json").write_text(
        json.dumps({
            "source_provider": "account:zai-start-plan",
            "provider": "snow-zai-start-plan",
            "model": "GLM-5.3-Flash",
            "reasoning": "high",
            "start_status": "available",
            "plan": "start-plan",
        }),
        encoding="utf-8",
    )
    zcode_wait = _make_card_task(
        store, repo, "pin-zcode-wait", title="zcode waiting", agent="zcode"
    )
    zcode_bad = _make_card_task(
        store, repo, "pin-zcode-bad", title="zcode bad", agent="zcode",
        state="running", stage="implement", started_at=started,
    )
    bad_dir = store.task_dir(zcode_bad)
    bad_dir.mkdir(parents=True, exist_ok=True)
    (bad_dir / "zcode-model.json").write_text("{", encoding="utf-8")

    archived = _make_card_task(
        store, repo, "pin-archived", title="archived pin", state="completed",
        stage="finalize", started_at=started, terminal_at="2026-11-22T10:24:00+00:00",
        source_path="plans/archived.md",
    )
    write_selection(
        store.task_dir(archived), ModelSelection(model="gpt-6.1-sol", reasoning="low")
    )
    task_archive.archive_task(store, store.get_task(archived))

    assert run_cli(["task", "list", "--cwd", str(repo), "--limit", "20", "--json"]) == 0
    rows = {row["task_id"]: row for row in json.loads(capsys.readouterr().out)["tasks"]}
    assert archived not in rows
    assert rows[both]["model_selection_request"] == {
        "model": "gpt-6.2-sol", "reasoning": "high",
    }
    assert "model_selection" not in rows[both]
    assert rows[model_only]["model_selection_request"] == {"model": "gpt-6.2-sol"}
    assert rows[tier_only]["model_selection_request"] == {"reasoning": "high"}
    assert rows[fast_only]["model_selection_request"] == {
        "model": "gpt-6.2-sol", "fast": True,
    }
    for bare in (blank, corrupt, zcode_wait, zcode_bad):
        assert "model_selection_request" not in rows[bare]
        assert "model_selection" not in rows[bare]
    assert rows[zcode]["model_selection"] == {
        "source_provider": "account:zai-start-plan",
        "provider": "snow-zai-start-plan",
        "model": "GLM-5.3-Flash",
        "reasoning": "high",
        "start_status": "available",
    }
    assert "plan" not in rows[zcode]["model_selection"]
    assert "model_selection_request" not in rows[zcode]

    # the executor payload a paired caller receives is the same list
    rpc = task_transport.local_dispatch(
        "list", {"cwd": str(repo), "limit": 20, "type": "queue"}
    )
    rpc_rows = {row["task_id"]: row for row in rpc["tasks"]}
    assert rpc_rows[both]["model_selection_request"]["reasoning"] == "high"
    assert rpc_rows[zcode]["model_selection"]["model"] == "GLM-5.3-Flash"

    assert run_cli(["task", "list", "--cwd", str(repo), "--limit", "20"]) == 0
    text = capsys.readouterr().out
    assert "\x1b[" not in text
    cards = {card["title"]: card for card in _task_cards(text)}
    assert cards["both pins"]["meta"].endswith(f"{both} · codex · gpt-6.2-sol (high)")
    assert cards["model only"]["meta"].endswith(f"{model_only} · codex · gpt-6.2-sol")
    assert cards["tier only"]["meta"].endswith(f"{tier_only} · codex · reasoning=high")
    assert cards["fast only"]["meta"].endswith(f"{fast_only} · codex · gpt-6.2-sol")
    assert cards["no pin"]["meta"].endswith(f"{blank} · codex")
    assert cards["corrupt pin"]["meta"].endswith(f"{corrupt} · codex")
    assert cards["zcode waiting"]["meta"].endswith(f"{zcode_wait} · zcode")
    assert "GLM" not in cards["zcode bad"]["meta"]
    assert " · zcode · implement · " in cards["zcode bad"]["meta"]
    assert re.search(
        r" · zcode · GLM-5\.3-Flash \(high\) · implement · \d{2}-\d{2} \d{2}:\d{2} → …$",
        cards["zcode pin"]["meta"],
    )

    assert run_cli(
        ["task", "list", "--cwd", str(repo), "--type", "history", "--json"]
    ) == 0
    history = json.loads(capsys.readouterr().out)["tasks"]
    archived_row = next(row for row in history if row["task_id"] == archived)
    assert archived_row["archived"] is True
    assert archived_row["model_selection_request"] == {
        "model": "gpt-6.1-sol", "reasoning": "low",
    }
    assert run_cli(["task", "list", "--cwd", str(repo), "--type", "history"]) == 0
    archived_card = next(
        card for card in _task_cards(capsys.readouterr().out) if archived in card["meta"]
    )
    assert " · codex · gpt-6.1-sol (low) · " in archived_card["meta"]
    assert "[archived]" in archived_card["meta"]
    assert archived_card["plan"] is not None and "↳ plans/archived.md" in archived_card["plan"]

    assert run_cli(["task", "show", archived, "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)["task"]
    assert shown["model_selection_request"]["model"] == "gpt-6.1-sol"
    assert run_cli(["task", "show", both, "--json"]) == 0
    shown_hot = json.loads(capsys.readouterr().out)["task"]
    assert shown_hot["model_selection_request"]["reasoning"] == "high"

    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(task_view, "stdout_is_tty", lambda: True)
    assert run_cli(["task", "list", "--cwd", str(repo), "--limit", "20"]) == 0
    colored = capsys.readouterr().out
    assert "\x1b[2mgpt-6.2-sol (high)\x1b[0m" in colored
    assert "\x1b[2mreasoning=high\x1b[0m" in colored
    assert "\x1b[2mGLM-5.3-Flash (high)\x1b[0m" in colored
    assert "\x1b[38;5;146mcodex\x1b[0m" in colored
    assert "\x1b[38;5;146mzcode\x1b[0m" in colored
    stripped = re.sub(r"\x1b\[[0-9;]*m", "", colored)
    assert f"{both} · codex · gpt-6.2-sol (high)" in stripped

    monkeypatch.setenv("NO_COLOR", "1")
    assert run_cli(["task", "list", "--cwd", str(repo), "--limit", "20"]) == 0
    no_color = capsys.readouterr().out
    assert "\x1b[" not in no_color
    assert f"{both} · codex · gpt-6.2-sol (high)" in no_color
    assert f"{zcode} · zcode · GLM-5.3-Flash (high)" in no_color

    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(task_view, "stdout_is_tty", lambda: False)
    assert run_cli(["task", "list", "--cwd", str(repo), "--limit", "20"]) == 0
    plain = capsys.readouterr().out
    assert "\x1b[" not in plain
    assert f"{both} · codex · gpt-6.2-sol (high)" in plain

    def legacy_executor(**_kwargs: object) -> dict:
        return {
            "type": "queue",
            "tasks": [{
                "task_id": "t-legacy",
                "agent": "codex",
                "state": "queued",
                "stage": "preflight",
                "title": "legacy executor",
                "source_path": None,
                "started_at": None,
                "terminal_at": None,
            }],
            "pagination": {"limit": 10, "has_more": False, "next_cursor": None},
        }

    from snow_agent.core import services

    monkeypatch.setattr(services, "list_delegations", legacy_executor)
    assert run_cli(["task", "list", "--json"]) == 0
    legacy_json = json.loads(capsys.readouterr().out)
    assert "model_selection_request" not in legacy_json["tasks"][0]
    assert run_cli(["task", "list"]) == 0
    legacy_card = next(
        card for card in _task_cards(capsys.readouterr().out) if "t-legacy" in card["meta"]
    )
    assert legacy_card["meta"].endswith("t-legacy · codex")



def test_append_acceptance_and_snapshot(snow_config, tmp_path, capsys):
    from snow_agent.core import task_addenda
    from snow_agent.core.task_store import sha256_hex

    store = TaskStore()
    task_id = delegation.submit_task(
        cwd=str(tmp_path), agent="snow", input_text="original", workflow="free", store=store,
        idempotency_key="append",
    )["task_id"]
    text = "  private-marker\r\n补充\n "
    for seq, (state, stage, delivery) in enumerate([
        ("queued", "commit", "next_round"), ("running", "preflight", "next_round"),
        ("running", "implement", "immediate"), ("running", "validate", "immediate"),
        ("paused", "implement", "after_resume"), ("blocked", "preflight", "next_round"),
        ("unknown", "implement", "next_round"), ("failed", "implement", "next_round"),
    ], 1):
        store.update_task(task_id, state=state, stage=stage)
        assert run_cli(["task", "append", task_id, "--message", text, "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == {
            "task_id": task_id, "state": state, "stage": stage, "delivery": delivery,
            "schema_version": 1, "ok": True, "seq": seq,
        }
    for bad in ("", "  ", "x\0y", "\ud800", "雪" * 5462):
        with pytest.raises(SnowError) as error:
            task_addenda.append_instruction(store, task_id, bad)
        assert error.value.code == "invalid_task_input"
    for state, stage, expected in (
        ("running", "commit", "append_stage_not_allowed"),
        ("paused", "finalize", "append_stage_not_allowed"),
        ("completed", "implement", "invalid_task_state"),
        ("cancelled", "preflight", "invalid_task_state"),
    ):
        store.update_task(task_id, state=state, stage=stage)
        with pytest.raises(SnowError) as error:
            task_addenda.append_instruction(store, task_id, text)
        assert error.value.code == expected and error.value.details["state"] == state
    store.update_task(task_id, state="queued", stage="preflight", agent="codex")
    assert run_cli(["task", "append", task_id, "--message", text, "--json"]) != 0
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "append_agent_unsupported"
    assert error["details"] == {"agent": "codex", "supported": ["snow", "zcode"]}
    steps = store.steps_for(task_id, kind="addendum")
    assert len(steps) == 8 and "private-marker" not in str(steps)
    first = steps[0]["detail"]
    assert first["file"] == "addenda/0001.md" and first["sha256"] == sha256_hex(text.encode())
    assert task_addenda.read_text(store, task_id, first) == text
    (store.task_dir(task_id) / first["file"]).write_text("modified")
    with pytest.raises(SnowError) as error:
        task_addenda.read_text(store, task_id, first)
    assert error.value.code == "addendum_snapshot_mismatch"
    assert error.value.code in delegation.NON_RETRYABLE_REASONS
    store.mark_terminal(task_id, "cancelled")
    view = delegation.show_task(task_id, store=store)
    assert view["addenda"]["items"][0] == {
        "seq": 1, "created_at": steps[0]["created_at"],
        "bytes": len(text.encode()), "applied": False,
    }
    assert "private-marker" not in str(view)
    assert run_cli(["task", "show", task_id]) == 0
    assert "addenda: 8 total, 8 pending" in capsys.readouterr().out
    task_archive.archive_task(store, store.get_task(task_id))
    assert delegation.show_task(task_id, store=store)["addenda"] == view["addenda"]


def test_zcode_presence_requires_matching_pid_and_directory(tmp_path, monkeypatch):
    import sqlite3

    from snow_agent.adapters import zcode

    monkeypatch.setenv("ZCODE_DATA_BASE_DIR", str(tmp_path))
    db = tmp_path / ".zcode/cli/db/db.sqlite"
    assert zcode.running_session(123, tmp_path) is None and not db.exists()
    db.parent.mkdir(parents=True)
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE session (id, directory)")
        assert zcode.running_session(123, tmp_path) is None
        conn.execute("CREATE TABLE session_runtime_presence (process_id, session_id)")
        conn.execute("INSERT INTO session VALUES ('correct', ?)", (str(tmp_path),))
        conn.execute("INSERT INTO session_runtime_presence VALUES (123, 'correct')")
    assert zcode.running_session(122, tmp_path) is None
    assert zcode.running_session(123, tmp_path.parent) is None
    assert zcode.running_session(123, tmp_path) == "correct"
