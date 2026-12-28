"""Exercise synchronous reporting through the real CLI, socket and Git boundary."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from _platform_checks import assert_private
from snow_agent.cli.app import run_cli
from snow_agent.core import delegation, task_ipc
from snow_agent.core.platform_ipc import endpoint_exists
from snow_agent.core.task_store import TaskStore, sha256_hex
from test_task_units import git, make_repo


@pytest.fixture
def report_task(tmp_path, monkeypatch):
    base = tmp_path / ("配置" * 14) / "state"
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(base))
    repo = make_repo(tmp_path / "repo")
    store = TaskStore()
    result = delegation.submit_task(
        cwd=str(repo), agent="codex", input_text="Implement the feature and test it.",
        idempotency_key="report-test", store=store,
    )
    task_id = result["task_id"]
    from snow_agent.runtime.worker import Worker

    worker = Worker(store, task_id)
    worker._run_preflight(store.get_task(task_id))
    store.update_task(task_id, state="running", stage="implement")
    worker._ensure_ipc()
    endpoint = store.socket_path(task_id)
    assert endpoint_exists(endpoint)
    assert_private(endpoint, 0o600)
    assert_private(endpoint.parent, 0o700)

    def round_at(stage):
        prior = store.active_attempt(task_id, store.get_task(task_id)["stage"])
        if prior:
            store.finish_attempt(prior["attempt_id"], "done")
        store.set_stage(task_id, stage)
        attempt = store.create_attempt(
            task_id, stage, "start", report_token_digest=sha256_hex(b"test-token"),
        )
        for key, value in worker._agent_env(attempt, "test-token").items():
            monkeypatch.setenv(key, value)
        assert os.environ["SNOW_TASK_SOCKET"] == str(endpoint)
        return attempt

    round_at("implement")
    try:
        yield store, task_id, repo, round_at
    finally:
        worker._teardown()
        assert not endpoint.exists()


def implemented(**updates):
    return {
        "schema_version": 1, "summary": "Added feature", "plan_adjustments": "Reviewed; none",
        "tests": "python -m pytest: passed", "tests_passed": True, "no_change": False,
        **updates,
    }


def report(store, task_id, stage, data, capsys):
    path = store.task_dir(task_id) / "report.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    rc = run_cli([
        "task", "report", task_id, "--stage", stage, "--evidence-file", str(path), "--json",
    ])
    captured = capsys.readouterr()
    return rc, json.loads(captured.out)


def test_rejected_report_is_corrected_in_same_round_and_commit_is_synchronous(report_task, capsys):
    store, task_id, repo, round_at = report_task
    baseline = git("rev-parse", "HEAD", cwd=repo)
    (repo / "feature.py").write_text("VALUE = 1\n")
    for data, field in ((implemented(tests=" "), "tests"),
                        (implemented(tests_passed=False), "tests_passed"),
                        (implemented(no_change=True), "no_change")):
        rc, result = report(store, task_id, "implemented", data, capsys)
        assert rc != 0 and field in result["error"]["message"]
        assert result["error"]["next_steps"]
        assert store.latest_report(task_id, "implemented") is None
    rc, result = report(store, task_id, "implemented", implemented(), capsys)
    assert rc == 0 and result["status"] == "accepted"
    assert git("rev-parse", "HEAD", cwd=repo) == baseline
    assert delegation.verify_task(
        {**store.get_task(task_id), "worker_pid": None}, store=store,
    )["stage"] == "commit"
    assert not store.steps_for(task_id, kind="validation_run")
    round_at("commit")
    rc, result = report(store, task_id, "committed", {"schema_version": 1}, capsys)
    assert rc != 0 and "commit_message" in result["error"]["message"]
    data = {"schema_version": 1, "commit_message": "feat: add feature\n\nVerified by tests"}
    rc, result = report(store, task_id, "committed", data, capsys)
    assert rc == 0 and result["status"] == "accepted"
    head = git("rev-parse", "HEAD", cwd=repo)
    assert head != baseline
    assert git("status", "--porcelain", cwd=repo) == ""
    assert git("log", "-1", "--format=%B", cwd=repo) == data["commit_message"]
    rc2, duplicate = report(store, task_id, "committed", data, capsys)
    assert rc2 == 0 and duplicate["receipt_id"] == result["receipt_id"]
    assert git("rev-parse", "HEAD", cwd=repo) == head
    assert len(store.steps_for(task_id, kind="commit_done")) == 1
    rc, conflict = report(
        store, task_id, "committed", dict(data, commit_message="different"), capsys,
    )
    assert rc != 0 and conflict["error"]["code"] == "report_conflict"
    accepted = store.latest_report(task_id, "committed")
    assert json.loads(Path(accepted["evidence_path"]).read_text()) == data


def test_report_does_not_bypass_a_stale_inherited_endpoint(report_task, capsys, monkeypatch):
    store, task_id, _, _ = report_task
    monkeypatch.setenv("SNOW_TASK_SOCKET", str(store.task_dir(task_id) / "task.sock"))
    rc, result = report(store, task_id, "implemented", implemented(no_change=True), capsys)
    assert rc != 0 and result["error"]["code"] == "task_ipc_unreachable"
    assert store.latest_report(task_id, "implemented") is None


def test_content_drift_is_rejected_before_committing_and_can_be_fixed(report_task, capsys):
    store, task_id, repo, round_at = report_task
    target = repo / "feature.py"
    target.write_text("VALUE = 1\n")
    assert report(store, task_id, "implemented", implemented(), capsys)[0] == 0
    round_at("commit")
    target.write_text("VALUE = 2\n")
    message = {"schema_version": 1, "commit_message": "feat: add feature"}
    rc, result = report(store, task_id, "committed", message, capsys)
    assert rc != 0 and result["error"]["code"] == "commit_precondition_failed"
    assert result["error"]["next_steps"]
    assert not store.steps_for(task_id, kind="commit_done")
    assert store.latest_report(task_id, "committed") is None
    target.write_text("VALUE = 1\n")
    assert report(store, task_id, "committed", message, capsys)[0] == 0


def test_accepted_implementation_evidence_cannot_be_replaced(report_task, capsys):
    store, task_id, repo, _ = report_task
    (repo / "feature.py").write_text("VALUE = 1\n")
    data = implemented()
    rc, accepted = report(store, task_id, "implemented", data, capsys)
    assert rc == 0
    rc, duplicate = report(store, task_id, "implemented", data, capsys)
    assert rc == 0 and duplicate["receipt_id"] == accepted["receipt_id"]
    rc, conflict = report(store, task_id, "implemented", implemented(summary="different"), capsys)
    assert rc != 0 and conflict["error"]["code"] == "report_conflict"
    persisted = store.latest_report(task_id, "implemented")
    assert json.loads(Path(persisted["evidence_path"]).read_text()) == data
    assert len(store.steps_for(task_id, kind="implementation_accepted")) == 1


@pytest.mark.parametrize("case", ["wrong_stage", "cancelled", "stale", "plan", "branch"])
def test_invalid_task_state_is_rejected_immediately(report_task, capsys, monkeypatch, case):
    store, task_id, repo, _ = report_task
    (repo / "feature.py").write_text("VALUE = 1\n")
    stage = "implemented"
    if case == "wrong_stage":
        stage = "committed"
    elif case == "cancelled":
        store.update_task(task_id, cancel_requested=1)
    elif case == "stale":
        monkeypatch.setenv("SNOW_REPORT_TOKEN", "other-token")
    elif case == "plan":
        Path(store.get_task(task_id)["input_path"]).write_text("Changed goals")
    elif case == "branch":
        git("checkout", "-qb", "other", cwd=repo)
    rc, result = report(store, task_id, stage, implemented(), capsys)
    assert rc != 0 and result["error"]["next_steps"]
    assert store.latest_report(task_id, stage) is None


def test_head_advance_during_implementation_is_allowed(report_task, capsys):
    store, task_id, repo, round_at = report_task
    # An independent commit lands before the task finishes implementation.
    (repo / "side.txt").write_text("side\n")
    git("add", "side.txt", cwd=repo)
    git("commit", "-qm", "side commit", cwd=repo)
    side_head = git("rev-parse", "HEAD", cwd=repo)

    (repo / "feature.py").write_text("VALUE = 1\n")
    rc, _ = report(store, task_id, "implemented", implemented(), capsys)
    assert rc == 0
    round_at("commit")
    rc, _ = report(
        store,
        task_id,
        "committed",
        {"schema_version": 1, "commit_message": "feat: add feature"},
        capsys,
    )
    assert rc == 0
    new_head = git("rev-parse", "HEAD", cwd=repo)
    assert git("rev-parse", f"{new_head}^", cwd=repo) == side_head
    assert git("status", "--porcelain", cwd=repo) == ""


def test_no_change_report_matches_reality_and_creates_no_empty_commit(report_task, capsys):
    store, task_id, repo, round_at = report_task
    baseline = git("rev-parse", "HEAD", cwd=repo)
    assert report(store, task_id, "implemented", implemented(no_change=True), capsys)[0] == 0
    round_at("commit")
    data = {"schema_version": 1, "commit_message": "No changes required after review"}
    assert report(store, task_id, "committed", data, capsys)[0] == 0
    assert git("rev-parse", "HEAD", cwd=repo) == baseline
    assert len(store.steps_for(task_id, kind="no_change")) == 1


@pytest.mark.parametrize("case", ["missing", "bad_json", "not_object", "large", "unicode", "nan"])
def test_malformed_evidence_is_rejected_with_recovery_guidance(report_task, capsys, case):
    store, task_id, repo, _ = report_task
    path = store.task_dir(task_id) / "invalid.json"
    raw = {
        "bad_json": b"{", "not_object": b"[]", "large": b" " * (256 * 1024 + 1),
        "unicode": b'{"summary":"\\ud800"}', "nan": b'{"summary":NaN}',
    }.get(case)
    if raw is not None:
        path.write_bytes(raw)
    rc = run_cli(["task", "report", task_id, "--stage", "implemented",
                  "--evidence-file", str(path), "--json"])
    result = json.loads(capsys.readouterr().out)
    assert rc != 0 and result["error"]["code"] == "invalid_evidence"
    assert result["error"]["next_steps"]
    assert store.latest_report(task_id, "implemented") is None


def test_plan_snapshot_is_checked_before_commit(report_task, capsys):
    store, task_id, repo, round_at = report_task
    (repo / "feature.py").write_text("VALUE = 1\n")
    assert report(store, task_id, "implemented", implemented(), capsys)[0] == 0
    round_at("commit")
    plan = Path(store.get_task(task_id)["input_path"])
    original = plan.read_bytes()
    plan.write_text("Changed acceptance criteria")
    data = {"schema_version": 1, "commit_message": "feat: add feature"}
    rc, result = report(store, task_id, "committed", data, capsys)
    assert rc != 0 and result["error"]["code"] == "invalid_evidence"
    assert not store.steps_for(task_id, kind="commit_done")
    plan.write_bytes(original)
    assert report(store, task_id, "committed", data, capsys)[0] == 0


@pytest.mark.parametrize("accepted", [True, False])
def test_persisted_legacy_validation_stage_resumes_without_test_reruns(report_task, accepted):
    store, task_id, _, _ = report_task
    store.update_task(task_id, state="blocked", stage="validate", session_id="existing-session")
    if accepted:
        store.add_step(task_id, "validate", "validated", {"snapshots": []})
    verdict = delegation.verify_task(store.get_task(task_id), store=store)
    assert verdict["action"] == "requeue"
    assert verdict["stage"] == ("commit" if accepted else "implement")
    assert not store.steps_for(task_id, kind="validation_run")


@pytest.mark.parametrize("operation", ["rename", "delete"])
def test_reports_commit_already_staged_renames_and_deletions(report_task, capsys, operation):
    store, task_id, repo, round_at = report_task
    if operation == "rename":
        git("mv", "README.md", "说明 文档.md", cwd=repo)
    else:
        git("rm", "README.md", cwd=repo)
    assert report(store, task_id, "implemented", implemented(), capsys)[0] == 0
    round_at("commit")
    rc, result = report(store, task_id, "committed", {
        "schema_version": 1, "commit_message": f"refactor: {operation} documentation",
    }, capsys)
    assert rc == 0, result
    assert git("status", "--porcelain", cwd=repo) == ""
    assert not (repo / "README.md").exists()
    if operation == "rename":
        assert (repo / "说明 文档.md").read_text() == "# test\n"


def _clear_task_env(monkeypatch) -> None:
    for name in (
        "SNOW_TASK_SOCKET", "SNOW_REPORT_TOKEN", "SNOW_ATTEMPT_ID",
        "SNOW_TASK_ID", "SNOW_TASK_DIR",
    ):
        monkeypatch.delenv(name, raising=False)


def test_summary_implemented_then_committed_without_socket(report_task, capsys, monkeypatch):
    """Coding implemented no longer needs the socket; commit still commits."""
    store, task_id, repo, round_at = report_task
    _clear_task_env(monkeypatch)
    baseline = git("rev-parse", "HEAD", cwd=repo)
    (repo / "feature.py").write_text("VALUE = 1\n")
    rc = run_cli([
        "task", "report", task_id, "--stage", "implemented",
        "--summary", "Added feature", "--json",
    ])
    result = json.loads(capsys.readouterr().out)
    assert rc == 0, result
    assert result["status"] == "accepted"
    assert git("rev-parse", "HEAD", cwd=repo) == baseline
    assert task_ipc.implementation_ready(store, task_id)
    rc = run_cli([
        "task", "report", task_id, "--stage", "implemented",
        "--summary", "Added feature", "--json",
    ])
    duplicate = json.loads(capsys.readouterr().out)
    assert rc == 0 and duplicate["receipt_id"] == result["receipt_id"]
    rc = run_cli([
        "task", "report", task_id, "--stage", "implemented",
        "--summary", "different", "--json",
    ])
    conflict = json.loads(capsys.readouterr().out)
    assert rc != 0 and conflict["error"]["code"] == "report_conflict"
    round_at("commit")
    message = {"schema_version": 1, "commit_message": "feat: add feature"}
    rc, committed = report(store, task_id, "committed", message, capsys)
    assert rc == 0, committed
    assert git("rev-parse", "HEAD", cwd=repo) != baseline
    assert git("log", "-1", "--format=%B", cwd=repo) == message["commit_message"]
    assert store.get_task(task_id)["state"] == "running"


def test_free_done_report_completes_without_socket(snow_config, tmp_path, monkeypatch, capsys):
    _clear_task_env(monkeypatch)
    store = TaskStore()
    project = tmp_path / "proj"
    project.mkdir()
    first = delegation.submit_task(
        cwd=str(project), agent="cursor", input_text="同步候选分支远端差异",
        workflow="free", idempotency_key="free-done", title="同步分支", store=store,
    )
    task_id = first["task_id"]
    store.update_task(
        task_id, state="blocked", stage="implement",
        blocked_reason="agent_processes_alive",
        blocked_detail=json.dumps({"pgid": 1, "message": "still alive"}),
    )
    other = delegation.submit_task(
        cwd=str(project), agent="cursor", input_text="follow up",
        workflow="free", idempotency_key="free-next", title="后续", store=store,
    )
    holders = store.project_active_tasks(str(project.resolve()))
    assert [row["task_id"] for row in holders] == [other["task_id"]]
    rc = run_cli([
        "task", "report", task_id, "--stage", "done",
        "--summary", "分支差异已写入报告", "--json",
    ])
    body = json.loads(capsys.readouterr().out)
    assert rc == 0, body
    assert body["status"] == "accepted"
    task = store.get_task(task_id)
    assert task["state"] == "completed"
    assert task["stage"] == "finalize"
    assert task["terminal_at"]
    holders = {row["task_id"] for row in store.project_active_tasks(task["project_key"])}
    assert task_id not in holders
    assert other["task_id"] in holders
    rc = run_cli([
        "task", "report", task_id, "--stage", "done",
        "--summary", "另一份总结", "--json",
    ])
    again = json.loads(capsys.readouterr().out)
    assert rc == 0 and again["status"] == "already_completed"
    assert store.get_task(task_id)["state"] == "completed"
    # The coding stage name with a summary is the same free completion.
    parked = delegation.submit_task(
        cwd=str(project), agent="cursor", input_text="only chat",
        workflow="free", idempotency_key="free-impl", title="只聊天", store=store,
    )
    store.update_task(parked["task_id"], state="running", stage="implement")
    rc = run_cli([
        "task", "report", parked["task_id"], "--stage", "implemented",
        "--summary", "聊完了", "--json",
    ])
    done = json.loads(capsys.readouterr().out)
    assert rc == 0, done
    assert store.get_task(parked["task_id"])["state"] == "completed"


def test_report_help_documents_the_local_commands(capsys):
    assert run_cli(["task", "report", "--help"]) == 0
    text = capsys.readouterr().out
    assert "--stage done" in text
    assert "--summary" in text
    assert "--stage implemented" in text
    assert "--stage committed" in text
    assert "tests_passed" in text
    assert "commit_message" in text
    assert "not required" in text


def test_instruction_gate_and_recovery(report_task, capsys, monkeypatch):
    from snow_agent.core import services, task_addenda
    from snow_agent.core.errors import SnowError

    store, task_id, repo, _ = report_task
    store.update_task(task_id, agent="snow")
    (repo / "new").write_text("first")
    services.append_delegation(task_id, message="extra")
    rc, result = report(store, task_id, "implemented", implemented(), capsys)
    assert rc and result["error"]["code"] == "addendum_pending"
    monkeypatch.delenv("SNOW_TASK_SOCKET")
    rc, result = report(store, task_id, "implemented", implemented(), capsys)
    assert rc and result["error"]["code"] == "addendum_pending"
    with pytest.raises(SnowError) as err:
        task_ipc.submit_local_report(task_id, "implemented", summary="done", store=store)
    assert err.value.code == "addendum_pending"
    attempt = store.active_attempt(task_id, "implement")
    task_addenda.record_applied(store, attempt, 1, "steer")
    assert task_ipc.submit_local_report(task_id, "implemented", summary="done")["ok"]
    assert delegation._implementation_ready(store, task_id)
    with pytest.raises(SnowError) as err:
        services.append_delegation(task_id, message="too late")
    assert err.value.code == "append_stage_not_allowed"
    store.update_task(task_id, state="queued")
    services.append_delegation(task_id, message="next")
    store.update_task(task_id, state="running")
    assert not delegation._implementation_ready(store, task_id)
    assert delegation.verify_task(store.get_task(task_id), store=store)["stage"] == "implement"


def test_append_during_report_validation(report_task, monkeypatch):
    from snow_agent.core import services
    from snow_agent.core.errors import SnowError

    store, task_id, _, _ = report_task
    store.update_task(task_id, agent="zcode")
    check = task_ipc._check_workspace_baselines

    def race(*args):
        snapshots = check(*args)
        services.append_delegation(task_id, message="after validation")
        return snapshots

    monkeypatch.setattr(task_ipc, "_check_workspace_baselines", race)
    with pytest.raises(SnowError) as err:
        task_ipc.submit_local_report(task_id, "implemented", summary="done")
    assert err.value.code == "addendum_pending"
    assert not store.latest_step(task_id, "implementation_accepted")
    assert not store.latest_report(task_id, "implemented")


def test_free_done_checks_latest_instruction_round(report_task):
    from snow_agent.core import services, task_addenda
    from snow_agent.core.errors import SnowError

    store, task_id, _, round_at = report_task
    store.update_task(task_id, agent="snow", workflow="free")
    services.append_delegation(task_id, message="extra")
    task_addenda.record_applied(store, store.active_attempt(task_id, "implement"), 1, "steer")
    latest = round_at("implement")
    with pytest.raises(SnowError) as err:
        task_ipc.submit_local_report(task_id, "done", summary="done")
    assert err.value.code == "addendum_pending"
    task_addenda.record_applied(store, latest, 1, "prompt")
    assert task_ipc.submit_local_report(task_id, "done", summary="done")["ok"]
    assert store.get_task(task_id)["state"] == "completed"
