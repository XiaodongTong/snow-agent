"""Delegation adapter contract tests for the fake ZCode bundled CLI.

Runs the real daemon, workers and store against the scripted fake
``node <zcode.cjs>`` (single stdout envelope, ``--resume <id>``, ``--attach``
plan snapshot, argv prompt; see conftest). Shared runtime invariants live in
``test_delegation_loop.py`` and ``test_delegation_recovery.py``; the inherited
``JsonlProcess`` contracts run once in ``test_delegation_loop_opencode.py``.
ZCode overrides the process class (envelope stdout, stop), so this module
covers its envelope session lifecycle and adapter launch/stop/free contracts.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import _agent_matrix as matrix
from _agent_matrix import JsonlAgentHarness

pytestmark = [pytest.mark.e2e, pytest.mark.e2e_delegation]


class ZCodeHarness(JsonlAgentHarness):
    AGENT = "zcode"
    CONFIG_ENV = "SNOW_FAKE_ZCODE_CONFIG"
    CONFIG_NAME = "fake-zcode-config.json"
    ARGV_DUMP_ENV = "SNOW_FAKE_ZCODE_ARGV_DUMP"
    PROMPT_DUMP_ENV = "SNOW_FAKE_ZCODE_DUMP_PROMPTS"


harness = matrix.make_harness_fixture("fake_zcode_bin", ZCodeHarness)


def test_happy_path_single_repo(harness, tmp_path: Path) -> None:
    matrix.happy_path(harness, tmp_path)


def test_missing_report_auto_resume_same_session(harness, tmp_path: Path) -> None:
    matrix.missing_report_auto_resume_same_session(harness, tmp_path)


def test_agent_exit_one_blocks_with_stderr_tail(harness, tmp_path: Path) -> None:
    matrix.agent_exit_one_blocks_with_stderr_tail(harness, tmp_path)


def test_zero_event_rounds_exhaust_budget_block(harness, tmp_path: Path) -> None:
    matrix.zero_event_rounds_exhaust_budget_block(harness, tmp_path)


def test_cancel_running_stops_process_group(harness, tmp_path: Path) -> None:
    matrix.cancel_running_stops_process_group(harness, tmp_path)


def test_agent_self_test_failure_without_session_blocks_resume(harness, tmp_path: Path) -> None:
    matrix.agent_self_test_failure_blocks_then_resumes(harness, tmp_path)


def test_worker_crash_envelope_agent_commits_with_new_session(
    harness, tmp_path: Path
) -> None:
    matrix.worker_crash_envelope_agent_commits_with_new_session(harness, tmp_path)


def test_launch_argv_exact_paths(harness, tmp_path: Path) -> None:
    """The bundle CLI receives the repo as --cwd and the plan as --attach."""
    repo = matrix.make_repo(tmp_path / "repo")
    harness.add_project(repo)
    task_id = harness.submit(repo)["task_id"]
    harness.wait_for(task_id, "completed")
    store = harness.store()
    session = matrix.fake_session_id(store, task_id)
    lines = matrix.argv_lines(harness)
    assert len(lines) == 2
    matrix.assert_round_argv(
        harness, lines[0], resumed=False, session_id=None,
        cwd=repo, attach=store.task_dir(task_id) / "input.md",
    )
    matrix.assert_round_argv(
        harness, lines[1], resumed=True, session_id=session, cwd=repo,
    )


def test_zero_event_round_carries_no_envelope_session(harness, tmp_path: Path) -> None:
    """A killed/empty round never announces a session (no envelope on stdout)."""
    repo = matrix.make_repo(tmp_path / "repo")
    harness.add_project(repo, implement_steps=["zero_events", "report"])
    task_id = harness.submit(repo)["task_id"]
    final = harness.wait_for(task_id, "completed", timeout_s=120)
    assert final["commits"]
    # the fresh continuation launched without --resume: nothing to resume from
    lines = matrix.argv_lines(harness)
    assert "--resume" not in lines[0]
    assert "--resume" not in lines[1]
    matrix.assert_round_argv(
        harness, lines[2], resumed=True,
        session_id=matrix.fake_session_id(harness.store(), task_id),
    )


def test_free_workflow_runs_prompt_without_commit(harness, tmp_path: Path) -> None:
    matrix.free_workflow_runs_prompt_without_commit(harness, tmp_path)


def _session_log(store, task_id: str) -> list[dict]:
    import json

    path = store.task_dir(task_id) / "fake-zcode-sessions.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def test_implement_credential_expiry_auto_recovers_with_continue_and_zero_budget(
    harness, tmp_path: Path
) -> None:
    """AC 1 & 2: recover a mid-round 1003 via --continue without spending retry budget."""
    import json

    prepare_log = tmp_path / "prepare.jsonl"
    harness.config["prepare_log"] = str(prepare_log)
    repo = matrix.make_repo(tmp_path / "repo")
    harness.add_project(repo, implement_steps=["cred_expired", "report"])
    task_id = harness.submit(repo)["task_id"]

    final = harness.wait_for(task_id, "completed", timeout_s=120)
    assert final["error"] is None
    assert final["commits"]
    assert final["retry"]["attempts_used"] == 0
    assert final["credential_recovery"]["count"] == 1
    assert final["credential_recovery"]["latest_credential_expires_at"]

    store = harness.store()
    impl_attempts = store.attempts_for(task_id, "implement")
    assert [(a["kind"], a["state"]) for a in impl_attempts] == [
        ("start", "credential_expired"),
        ("credential_recovery", "done"),
    ]
    assert all(a["credential_expires_at"] for a in impl_attempts)
    # Distinct from real execution failures: no attempt_failed steps recorded.
    assert store.steps_for(task_id, kind="attempt_failed") == []
    rec_steps = store.steps_for(task_id, kind="credential_expired_recovery")
    assert len(rec_steps) == 1
    assert rec_steps[0]["detail"]["continuation"] == "continue"

    # Start fresh (--attach), then use --continue without --attach or --resume.
    # commit round uses --resume <session_id>; all 3 share the exact same session id.
    session = matrix.fake_session_id(store, task_id)
    assert final["session"]["id"] == session
    lines = matrix.argv_lines(harness)
    assert len(lines) == 3
    matrix.assert_round_argv(
        harness, lines[0], resumed=False, session_id=None,
        cwd=repo, attach=store.task_dir(task_id) / "input.md",
    )
    matrix.assert_round_argv(
        harness, lines[1], resumed=False, session_id=None, cwd=repo, continued=True,
    )
    matrix.assert_round_argv(
        harness, lines[2], resumed=True, session_id=session, cwd=repo,
    )
    sessions = _session_log(store, task_id)
    assert [s["mode"] for s in sessions] == ["start", "continue", "resume"]
    assert {s["session_id"] for s in sessions} == {session}
    # Credentials were re-resolved for each round (implement start, recovery, commit).
    prepares = [json.loads(line) for line in prepare_log.read_text(encoding="utf-8").splitlines()]
    assert len(prepares) == 3


def test_commit_credential_expiry_auto_recovers_with_resume(
    harness, tmp_path: Path
) -> None:
    """When session_id is already persisted (commit stage), credential recovery uses --resume."""
    repo = matrix.make_repo(tmp_path / "repo")
    harness.add_project(repo, commit_steps=["cred_expired", "report"])
    task_id = harness.submit(repo)["task_id"]

    final = harness.wait_for(task_id, "completed", timeout_s=120)
    assert final["error"] is None
    assert final["commits"]
    assert final["retry"]["attempts_used"] == 0
    assert final["credential_recovery"]["count"] == 1

    store = harness.store()
    session = matrix.fake_session_id(store, task_id)
    commit_attempts = store.attempts_for(task_id, "commit")
    assert [(a["kind"], a["state"]) for a in commit_attempts] == [
        ("start", "credential_expired"),
        ("credential_recovery", "done"),
    ]
    rec_steps = store.steps_for(task_id, kind="credential_expired_recovery")
    assert len(rec_steps) == 1
    assert rec_steps[0]["detail"]["continuation"] == "resume"

    lines = matrix.argv_lines(harness)
    assert len(lines) == 3
    matrix.assert_round_argv(harness, lines[1], resumed=True, session_id=session, cwd=repo)
    matrix.assert_round_argv(harness, lines[2], resumed=True, session_id=session, cwd=repo)


def test_preflight_and_free_credential_expiry_auto_recover(
    harness, tmp_path: Path
) -> None:
    """AC 1 & 5: preflight pending-commit and free rounds also recover via --continue."""
    # 1) Preflight pending-commit round expires mid-round, recovers via --continue,
    # commits the dirty file cleanly, and does NOT pollute task session_id.
    repo = matrix.make_repo(tmp_path / "preflight-repo")
    (repo / "plan-note.md").write_text("# pre-existing doc\n", encoding="utf-8")
    harness.add_project(
        repo,
        preflight_steps=["cred_expired", "commit_pending"],
        files=[{"repo": str(repo), "path": "src/feature.py", "content": "VALUE = 1\n"}],
        changes=[{"repo": str(repo), "paths": ["src/feature.py"]}],
    )
    task_id = harness.submit(repo)["task_id"]
    final = harness.wait_for(task_id, "completed", timeout_s=120)
    assert final["error"] is None
    assert final["retry"]["attempts_used"] == 0
    assert len(final["preflight_commits"]) == 1
    assert final["commits"]
    store = harness.store()
    pre_attempts = store.attempts_for(task_id, "preflight")
    assert [(a["kind"], a["state"]) for a in pre_attempts] == [
        ("pending_commit", "credential_expired"),
        ("credential_recovery", "done"),
    ]
    sessions = _session_log(store, task_id)
    # Preflight start and continuation share their own session.
    assert sessions[0]["stage"] == "preflight" and sessions[1]["stage"] == "preflight"
    assert sessions[1]["mode"] == "continue"
    assert sessions[0]["session_id"] == sessions[1]["session_id"]
    assert sessions[2]["stage"] == "implement" and sessions[2]["mode"] == "start"
    assert sessions[2]["session_id"] != sessions[0]["session_id"]

    # 2) Free workflow expires mid-round, recovers via --continue, finishes without commit.
    free_dir = tmp_path / "free-dir"
    free_dir.mkdir()
    harness.add_project(free_dir, implement_steps=["cred_expired", "noop"])
    free_id = harness.submit(free_dir, plan="inspect and summarize", workflow="free")["task_id"]
    free_final = harness.wait_for(free_id, "completed", timeout_s=120)
    assert free_final["workflow"] == "free"
    assert free_final["commits"] == []
    assert free_final["retry"]["attempts_used"] == 0
    assert free_final["credential_recovery"]["count"] == 1
    free_sessions = _session_log(store, free_id)
    assert [s["mode"] for s in free_sessions] == ["start", "continue"]
    assert free_sessions[0]["session_id"] == free_sessions[1]["session_id"]


def test_long_round_survives_multiple_short_ttl_expiries(
    harness, tmp_path: Path
) -> None:
    """AC 3: the session survives three or more consecutive token lifetimes."""
    harness.config["token_ttl_s"] = "1"
    repo = matrix.make_repo(tmp_path / "long-repo")
    harness.add_project(
        repo,
        implement_steps=[
            "cred_expired_after_ttl",
            "cred_expired_after_ttl",
            "cred_expired_after_ttl",
            "report",
        ],
    )
    task_id = harness.submit(repo)["task_id"]
    final = harness.wait_for(task_id, "completed", timeout_s=120)
    assert final["error"] is None
    assert final["commits"]
    assert final["retry"]["attempts_used"] == 0
    assert final["credential_recovery"]["count"] == 3

    store = harness.store()
    impl_attempts = store.attempts_for(task_id, "implement")
    assert [(a["kind"], a["state"]) for a in impl_attempts] == [
        ("start", "credential_expired"),
        ("credential_recovery", "credential_expired"),
        ("credential_recovery", "credential_expired"),
        ("credential_recovery", "done"),
    ]
    # Each recovery round received a strictly newer credential expiry timestamp.
    expiries = [a["credential_expires_at"] for a in impl_attempts]
    assert all(expiries)
    assert expiries == sorted(expiries) and len(set(expiries)) == len(expiries)

    # All 4 implement rounds + commit round stayed on the exact same session.
    session = matrix.fake_session_id(store, task_id)
    sessions = _session_log(store, task_id)
    assert [s["mode"] for s in sessions] == ["start", "continue", "continue", "continue", "resume"]
    assert {s["session_id"] for s in sessions} == {session}


def test_rapid_consecutive_credential_expiries_converge_to_failed_with_guidance(
    harness, tmp_path: Path
) -> None:
    """Repeated 1003 after refresh releases the queue and leaves recovery guidance."""
    from snow_agent.core import services

    repo = matrix.make_repo(tmp_path / "rapid-repo")
    # Every round immediately returns 1003 despite fresh 5h token -> rapid failure loop.
    harness.add_project(repo, implement_steps=["cred_expired"] * 10)
    task_id = harness.submit(repo)["task_id"]

    failed = harness.wait_for(task_id, "failed", timeout_s=60)
    assert failed["error"]["code"] == "credential_expired"
    assert failed["error"]["details"]["credential_expires_at"]
    assert failed["error"]["details"]["rapid_failures"] == 2
    assert failed["retry"]["attempts_used"] == 0
    assert any(
        "ZCode Desktop login" in step and "task resume" in step for step in failed["next_steps"]
    )

    store = harness.store()
    impl_attempts = store.attempts_for(task_id, "implement")
    # 1 initial expired round + 2 rapid recovery rounds -> halted (no infinite loop).
    assert [(a["kind"], a["state"]) for a in impl_attempts] == [
        ("start", "credential_expired"),
        ("credential_recovery", "credential_expired"),
        ("credential_recovery", "credential_expired"),
    ]

    # Paused releases the project queue so another task can run immediately.
    harness.set_steps(repo, implement=["noop"])
    follow_up = harness.submit(repo, plan="follow-up check", workflow="free")["task_id"]
    follow_done = harness.wait_for(follow_up, "completed", timeout_s=120)
    assert follow_done["workflow"] == "free"

    # After the user fixes login and resumes, the failed task completes cleanly.
    harness.set_steps(repo, implement=["report"])
    # Reset the per-task scripted step queue so the resumed round runs "report".
    step_file = store.task_dir(task_id) / "fake-step-implement"
    if step_file.exists():
        step_file.unlink()
    services.resume_delegation(task_id)
    resumed_done = harness.wait_for(task_id, "completed", timeout_s=120)
    assert resumed_done["error"] is None
    assert resumed_done["commits"]


def _wait_round(store, task_id, stage):
    import time

    path = store.task_dir(task_id) / (stage + ".waiting")
    deadline = time.monotonic() + 20
    while not path.exists():
        assert time.monotonic() < deadline, store.get_task(task_id)
        time.sleep(0.03)
    return path.with_suffix(".go")


@pytest.mark.parametrize("workflow,presence", [("coding", True), ("coding", False), ("free", True)])
def test_append_interrupts_and_preserves_checkout(harness, tmp_path, workflow, presence):
    import os
    import sqlite3

    from snow_agent.core import services, task_contract
    from snow_agent.core.util import group_alive

    repo = matrix.make_repo(tmp_path / "repo")
    second = "report" if workflow == "coding" else "noop"
    harness.add_project(repo, implement_steps=["wait_report", second])
    task_id = harness.submit(repo, workflow=workflow)["task_id"]
    store = harness.store()
    _wait_round(store, task_id, "implement")
    first = matrix.wait_for_agent_pid(store, task_id, "implement")
    sid = _session_log(store, task_id)[0]["session_id"]
    if not presence:
        db = Path(os.environ["ZCODE_DATA_BASE_DIR"]) / ".zcode/cli/db/db.sqlite"
        with sqlite3.connect(db) as conn:
            conn.execute("DELETE FROM session_runtime_presence")
    if workflow == "free":
        task = store.get_task(task_id)
        matrix.kill_worker(task)
        matrix.wait_worker_replaced(harness, task_id, task["worker_pid"])
    (repo / "partial").write_text("keep")
    if workflow == "coding" and presence:
        import signal

        from snow_agent.core import task_ipc
        from snow_agent.core.errors import SnowError

        pid = store.get_task(task_id)["worker_pid"]
        os.kill(pid, signal.SIGSTOP)
        try:
            services.append_delegation(task_id, message="check the existing file")
            appended = services.append_delegation(task_id, message="only test changes")
            with pytest.raises(SnowError) as err:
                task_ipc.submit_local_report(task_id, "implemented", summary="before interrupt")
            assert err.value.code == "addendum_pending"
        finally:
            os.kill(pid, signal.SIGCONT)
    else:
        appended = services.append_delegation(task_id, message="only test changes")
    assert appended["delivery"] == "immediate"
    final = harness.wait_for(task_id, ("completed", "failed", "blocked"), timeout_s=35)
    assert final["state"] == "completed" and final["addenda"]["pending"] == 0
    assert not group_alive(first["agent_pid"])
    assert (repo / "partial").read_text() == "keep"
    assert final["retry"]["attempts_used"] == 0 and not store.steps_for(task_id, "attempt_failed")
    assert [(a["kind"], a["state"]) for a in store.attempts_for(task_id, "implement")] == [
        ("start", "aborted"), ("addendum", "done"),
    ]
    launches = matrix.argv_lines(harness)
    assert all("--continue" not in argv for argv in launches)
    if presence:
        assert launches[1][launches[1].index("--resume") + 1] == sid
    else:
        assert "--attach" in launches[1] and "--resume" not in launches[1]
    prompt = matrix.prompt_blocks(harness)[1]
    assert prompt.index("only test changes") < prompt.index(task_contract.REPORT_NOTICE_MARK)
    if appended["seq"] == 2:
        assert prompt.index("check the existing file") < prompt.index("only test changes")
    assert store.steps_for(task_id, "addendum_round")[0]["detail"]["seq"] == appended["seq"]


def test_append_preflight_and_commit(harness, tmp_path):
    from snow_agent.core import services
    from snow_agent.core.errors import SnowError

    repo = matrix.make_repo(tmp_path / "repo")
    (repo / "dirty").write_text("pre-existing")
    harness.add_project(repo, preflight_steps=["wait_commit_pending"], commit_steps=["wait_report"])
    task_id = harness.submit(repo)["task_id"]
    resume = _wait_round(harness.store(), task_id, "preflight")
    assert services.append_delegation(task_id, message="extra tests")["delivery"] == "next_round"
    resume.touch()
    commit = _wait_round(harness.store(), task_id, "commit")
    with pytest.raises(SnowError) as err:
        services.append_delegation(task_id, message="too late")
    assert err.value.code == "append_stage_not_allowed"
    commit.touch()
    harness.wait_for(task_id, "completed", timeout_s=20)
    assert ["extra tests" in p for p in matrix.prompt_blocks(harness)] == [False, True, False]


def test_append_queued_private_snapshot(harness, tmp_path):
    matrix.plan_secret_stays_out_of_logs_store_and_show(harness, tmp_path)
