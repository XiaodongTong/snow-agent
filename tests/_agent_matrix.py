"""Shared scenario runners for the JSONL agent fakes (opencode/claude/agy/zcode/cursor).

The per-target files (``test_delegation_loop_opencode.py``,
``test_delegation_loop_claude_code.py``, ``test_delegation_loop_antigravity.py``,
``test_delegation_loop_zcode.py``, ``test_delegation_loop_cursor.py``) bind
their fake binary fixture to :func:`make_harness_fixture` and call the scenario
runners below. The runners are agent-agnostic and run against the real daemon,
real workers and the real SQLite store; only the agent binary is a scripted
double (see ``PYFAKE_JSONL_AGENT`` in conftest). Each scenario lives in one
place: runtime invariants are tested in ``test_delegation_loop.py`` and
``test_delegation_recovery.py`` (which call the agent-agnostic runners here),
OpenCode runs the contracts every ``JsonlProcess`` target inherits, and the
other targets add only the runners where their adapter differs. Envelope agents
(zcode) differ where the session id only exists at round end: the crash-adoption
runner below models the lost session handle, and per-target files add
launch-argv/zero-envelope cases.
"""

from __future__ import annotations

import ast
import contextlib
import json
import os
import shutil
import sys
import time
from pathlib import Path

import pytest

import test_delegation_loop as loop
from snow_agent.core import services
from snow_agent.core.util import group_alive, process_alive
from test_delegation_loop import git, make_repo
from test_delegation_recovery import kill_worker, wait_for_session, wait_worker_replaced


class JsonlAgentHarness(loop.Harness):
    """Harness for one JSONL agent target; only names and env vars differ."""

    AGENT = ""
    CONFIG_ENV = ""
    CONFIG_NAME = "fake-agent-config.json"
    ARGV_DUMP_ENV = ""
    PROMPT_DUMP_ENV = ""

    def __init__(self, config_dir: Path, workdir: Path) -> None:
        self.config_dir = config_dir
        self.workdir = workdir
        self.config_path = workdir / self.CONFIG_NAME
        self.argv_dump_path = workdir / "fake-agent-argv-dump.txt"
        self.prompt_dump_path = workdir / "fake-agent-prompts.txt"
        self.config: dict = {"projects": {}}
        self._write_config()
        os.environ[self.CONFIG_ENV] = str(self.config_path)
        os.environ[self.ARGV_DUMP_ENV] = str(self.argv_dump_path)
        os.environ[self.PROMPT_DUMP_ENV] = str(self.prompt_dump_path)

    def submit(self, repo: Path, plan: str = "implement the plan", **kwargs) -> dict:
        return services.submit_delegation(
            cwd=str(repo), agent=self.AGENT, task=plan, **kwargs
        )

    @property
    def cjs_path(self) -> str:
        """The bundle .cjs path the zcode adapter resolves (env override)."""
        return os.environ.get("SNOW_ZCODE_CJS_PATH", "")


@contextlib.contextmanager
def deployment(
    harness_cls: type[JsonlAgentHarness],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """One isolated deployment; stops the daemon after the test.

    Keep coverage of the original in-task socket path across adapters.
    The shared lifecycle harness exercises long configuration directories.
    """
    config_dir = loop.make_short_config_dir("snow-test-")
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(config_dir))
    loop.inject_fast_test_timings(monkeypatch)
    workdir = tmp_path / "delegation"
    workdir.mkdir()
    instance = harness_cls(config_dir, workdir)
    instance.start_daemon()
    try:
        yield instance
    finally:
        instance.stop_daemon()
        shutil.rmtree(config_dir, ignore_errors=True)


def make_harness_fixture(bin_fixture: str, harness_cls: type[JsonlAgentHarness]):
    """Build the per-target ``harness`` fixture bound to one fake binary."""

    @pytest.fixture
    def harness(
        request: pytest.FixtureRequest,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ):
        request.getfixturevalue(bin_fixture)
        with deployment(harness_cls, tmp_path, monkeypatch) as instance:
            yield instance

    return harness


# ---- per-agent adapter contract helpers -----------------------------------------

RESUME_FLAG = {
    "opencode": "-s",
    "claude-code": "--resume",
    "antigravity": "--conversation",
    "zcode": "--resume",
    "cursor": "--resume",
    "grok": "--resume",
}
SESSION_PREFIX = {"opencode": "ses_fake-", "zcode": "sess_fake-"}
PROMPT_IN_STDIN = {"opencode", "claude-code"}  # agy/zcode/cursor carry the prompt in argv


def argv_lines(harness: JsonlAgentHarness) -> list[list[str]]:
    """Every agent launch argv, in invocation order (fake argv dump)."""
    if not harness.argv_dump_path.exists():
        return []
    return [
        ast.literal_eval(line)
        for line in harness.argv_dump_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def prompt_blocks(harness: JsonlAgentHarness) -> list[str]:
    """Every prompt the fake received, in round order."""
    if not harness.prompt_dump_path.exists():
        return []
    text = harness.prompt_dump_path.read_text(encoding="utf-8")
    return [block for block in text.split("\n---END---\n") if block]


def assert_round_argv(
    harness: JsonlAgentHarness,
    argv: list[str],
    *,
    resumed: bool,
    session_id: str | None,
    cwd: Path | str | None = None,
    attach: Path | str | None = None,
    continued: bool = False,
) -> None:
    """Pin each adapter's verified launch argv (see src/snow_agent/adapters).

    ``argv`` is the fake's dump line: the adapter's arguments after the
    binary path. ``cwd``/``attach`` pin the zcode bundle CLI's working
    directory and plan attachment when the caller knows them.
    """
    rest = list(argv)
    agent = harness.AGENT
    if agent == "opencode":
        if resumed:
            assert rest == ["run", "-s", session_id, "--format", "json", "--auto"]
        else:
            assert rest == ["run", "--format", "json", "--auto"]
    elif agent == "claude-code":
        base = [
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--permission-mode",
            "bypassPermissions",
        ]
        if resumed:
            assert rest == ["-p", "--resume", session_id, *base]
        else:
            assert rest == base
    elif agent == "antigravity":
        base = ["--dangerously-skip-permissions", "--output-format", "stream-json"]
        assert rest[:3] == base
        assert rest[-2] == "-p"  # the prompt is the final argv value
        if resumed:
            assert rest[3:5] == ["--conversation", session_id]
            assert len(rest) == 7
        else:
            assert len(rest) == 5
    elif agent == "zcode":
        # node <zcode.cjs> --cwd <repo> --mode yolo --json
        # (--attach <plan snapshot> | --resume <session id>) --prompt <prompt>
        assert rest[0] == harness.cjs_path
        flags = rest[1:]
        if cwd is not None:
            assert flags[:2] == ["--cwd", str(cwd)]
        else:
            assert flags[0] == "--cwd" and os.path.isabs(flags[1])
        assert flags[2:5] == ["--mode", "yolo", "--json"]
        if resumed:
            assert flags[5:9] == ["--resume", session_id, "--prompt", flags[8]]
            assert len(flags) == 9
        elif continued:
            assert flags[5:8] == ["--continue", "--prompt", flags[7]]
            assert len(flags) == 8
        else:
            if attach is not None:
                assert flags[5:7] == ["--attach", str(attach)]
            else:
                assert flags[5] == "--attach" and os.path.isabs(flags[6])
            assert flags[7] == "--prompt" and flags[8] and len(flags) == 9
    elif agent in ("cursor", "grok"):
        # cursor-agent [--resume <id>] --print --output-format stream-json
        # --force --trust --workspace <cwd> --add-dir <task_dir> <prompt>
        expected = []
        if resumed:
            expected += ["--resume", session_id]
        expected += [
            "--print",
            "--output-format",
            "stream-json",
            "--force",
            "--trust",
        ]
        if agent == "grok":
            expected.append("--always-approve")
        expected.append("--workspace")
        assert rest[: len(expected)] == expected
        workspace = rest[len(expected)]
        assert os.path.isabs(workspace)
        if cwd is not None:
            assert workspace == str(cwd)
        if agent == "grok" and resumed:
            assert len(rest) == len(expected) + 2
            assert rest[-1]
            return
        assert rest[len(expected) + 1] == "--add-dir"
        assert os.path.isabs(rest[len(expected) + 2])
        assert rest[len(expected) + 3]  # positional prompt
        assert len(rest) == len(expected) + 4
    else:  # pragma: no cover - guards a misconfigured matrix file
        raise AssertionError(f"unknown agent {agent!r}")


def fake_session_id(store, task_id: str) -> str:
    return (store.task_dir(task_id) / "fake-session-id").read_text(encoding="utf-8").strip()


def wait_for_agent_pid(
    store, task_id: str, stage: str, timeout_s: float = 20.0
) -> dict:
    """The live agent process is recorded on the active attempt.

    Envelope agents (zcode) only announce their session at round end, so
    mid-round timing must key on the recorded agent pid instead of the
    session id.
    """
    deadline = time.monotonic() + timeout_s
    attempt: dict | None = None
    while time.monotonic() < deadline:
        attempt = store.active_attempt(task_id, stage)
        if attempt and attempt.get("agent_pid"):
            return attempt
        time.sleep(0.1)
    raise AssertionError(f"no live agent pid was recorded for {task_id}/{stage}")


# ---- scenario runners -------------------------------------------------------------


def happy_path(harness: JsonlAgentHarness, tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "repo")
    baseline = git("rev-parse", "HEAD", cwd=repo)
    harness.add_project(repo)
    result = harness.submit(repo)
    task_id = result["task_id"]
    assert result["state"] == "queued"
    assert result["workflow"] == "coding"

    final = harness.wait_for(task_id, "completed")
    head = git("rev-parse", "HEAD", cwd=repo)
    assert head != baseline
    assert git("status", "--porcelain", cwd=repo) == ""
    session = fake_session_id(harness.store(), task_id)
    assert final["session"]["id"] == session
    if harness.AGENT in SESSION_PREFIX:
        assert session.startswith(SESSION_PREFIX[harness.AGENT])
    assert final["commits"][0]["parent"] == baseline
    assert final["commits"][0]["head"] == head
    assert final["validation"][0]["status"] == "passed"
    assert final["plan_adjustments"]["no_change"] is False
    assert git("show", "-s", "--format=%s", "HEAD", cwd=repo).startswith("fake agent change")

    # launch contract: fresh implement round, resumed commit round
    lines = argv_lines(harness)
    assert len(lines) == 2
    assert_round_argv(harness, lines[0], resumed=False, session_id=None)
    assert_round_argv(harness, lines[1], resumed=True, session_id=session)
    # prompt channel: stdin for opencode/claude, argv value for agy; the plan
    # itself only travels as the read-only snapshot path inside the prompt
    blocks = prompt_blocks(harness)
    assert len(blocks) == 2
    assert "Goal: Complete the plan" in blocks[0]  # implement prompt
    assert "Goal: Review the current changes" in blocks[1]  # commit prompt
    if harness.AGENT in PROMPT_IN_STDIN:
        assert all("Goal: Complete the plan" not in repr(line) for line in lines)
    else:
        assert "Goal: Complete the plan" in lines[0][-1]


def missing_report_auto_resume_same_session(
    harness: JsonlAgentHarness, tmp_path: Path
) -> None:
    repo = make_repo(tmp_path / "repo")
    harness.add_project(repo, implement_steps=["missing", "report"])
    task_id = harness.submit(repo)["task_id"]
    final = harness.wait_for(task_id, "completed")
    assert final["commits"]
    store = harness.store()
    attempts = store.attempts_for(task_id, "implement")
    kinds = [a["kind"] for a in attempts]
    assert kinds[0] == "start"
    assert "missing_report" in kinds
    assert all(a["agent_pid"] for a in attempts)

    session = fake_session_id(store, task_id)
    lines = argv_lines(harness)
    assert len(lines) == 3  # implement start, implement continuation, commit
    assert RESUME_FLAG[harness.AGENT] not in lines[0]
    # both continuation rounds (missing report, commit) reused the session
    assert_round_argv(harness, lines[1], resumed=True, session_id=session)
    assert_round_argv(harness, lines[2], resumed=True, session_id=session)
    blocks = prompt_blocks(harness)
    assert "missing" in blocks[1]
    assert "implemented" in blocks[1]


def late_report_within_grace_is_accepted(
    harness: JsonlAgentHarness, tmp_path: Path
) -> None:
    repo = make_repo(tmp_path / "repo")
    harness.add_project(repo, implement_steps=["late_report"])
    harness.config["projects"][str(repo)]["implement"]["late_report_s"] = 0.3
    harness._write_config()
    task_id = harness.submit(repo)["task_id"]

    final = harness.wait_for(task_id, "completed", timeout_s=120)
    assert final["commits"]
    store = harness.store()
    attempts = store.attempts_for(task_id, "implement")
    assert [a["kind"] for a in attempts] == ["start"]
    # the report arrived after the round ended but inside the grace window
    assert store.report_for(task_id, attempts[0]["attempt_id"], "implemented") is not None
    result_path = store.task_dir(task_id) / "late-report-result.txt"
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and not result_path.exists():
        time.sleep(0.2)
    assert result_path.exists(), "the late reporter never recorded its outcome"
    content = result_path.read_text(encoding="utf-8")
    assert content.splitlines()[0] == "0"
    assert "accepted" in content


def agent_exit_one_blocks_with_stderr_tail(
    harness: JsonlAgentHarness, tmp_path: Path, *, stderr_message: str = "scripted failure"
) -> None:
    """Exit 1 is a failed execution: budget retries, then failed."""
    repo = make_repo(tmp_path / "repo")
    harness.add_project(repo, implement_steps=["fail_exit"] * 3)
    task_id = harness.submit(repo)["task_id"]
    final = harness.wait_for(task_id, "failed", timeout_s=120)
    assert final["error"]["code"] == "agent_failed"
    assert final["error"]["details"]["exit_code"] == 1
    assert stderr_message in final["error"]["details"]["stderr_tail"]
    # every round ended before announcing a session
    assert final["session"] is None
    attempts = harness.store().attempts_for(task_id, "implement")
    assert [a["kind"] for a in attempts] == ["start", "missing_report", "missing_report"]
    assert final["retry"]["attempts_used"] == 3
    assert git("status", "--porcelain", cwd=repo) == ""


def zero_event_round_gets_missing_report_continuation(
    harness: JsonlAgentHarness, tmp_path: Path
) -> None:
    """Exit 0 without events is a silent round: the loop continues fresh."""
    repo = make_repo(tmp_path / "repo")
    harness.add_project(repo, implement_steps=["zero_events", "report"])
    task_id = harness.submit(repo)["task_id"]
    final = harness.wait_for(task_id, "completed", timeout_s=120)
    assert final["commits"]
    store = harness.store()
    assert [a["kind"] for a in store.attempts_for(task_id, "implement")] == [
        "start",
        "missing_report",
    ]
    session = fake_session_id(store, task_id)
    assert final["session"]["id"] == session
    lines = argv_lines(harness)
    assert len(lines) == 3
    # the zero-event round announced no session, so the continuation cannot
    # resume: it starts a fresh session for the missing report
    for line in lines[:2]:
        assert RESUME_FLAG[harness.AGENT] not in line
    assert_round_argv(harness, lines[2], resumed=True, session_id=session)


def zero_event_rounds_exhaust_budget_block(
    harness: JsonlAgentHarness, tmp_path: Path
) -> None:
    repo = make_repo(tmp_path / "repo")
    harness.add_project(
        repo, implement_steps=["zero_events", "zero_events", "zero_events"]
    )
    task_id = harness.submit(repo)["task_id"]
    final = harness.wait_for(task_id, "failed", timeout_s=120)
    assert final["error"]["code"] == "missing_report"
    store = harness.store()
    auto_rounds = [
        a
        for a in store.attempts_for(task_id, "implement")
        if a["kind"] == "missing_report"
    ]
    assert len(auto_rounds) == 2  # first execution plus at most two retries
    assert final["session"] is None
    # failed frees the queue: the follow-up task is never blocked by it
    second = harness.submit(repo, plan="plan D")
    view = harness.wait_for(second["task_id"], ("running", "completed"), timeout_s=60)
    assert view["blocked_by"] is None


def cancel_running_stops_process_group(
    harness: JsonlAgentHarness, tmp_path: Path
) -> None:
    repo = make_repo(tmp_path / "repo")
    baseline = git("rev-parse", "HEAD", cwd=repo)
    harness.add_project(repo, commit_steps=["hang"])
    task_id = harness.submit(repo)["task_id"]
    harness.wait_for(task_id, "running", stage="commit")
    services.cancel_delegation(task_id)
    final = harness.wait_for(task_id, "cancelled", timeout_s=120)
    # the running agent's process group was confirmed stopped
    attempt = harness.store().active_attempt(task_id, "commit")
    assert attempt and attempt.get("agent_pid")
    assert group_alive(int(attempt["agent_pid"])) is False
    # the uncommitted implementation was this task's own unfinished work:
    # rolled back, no manual cleanup, no half-done commit
    assert final["commits"] == []
    assert git("status", "--porcelain", cwd=repo) == ""
    assert git("rev-parse", "HEAD", cwd=repo) == baseline


def agent_self_test_failure_blocks_then_resumes(
    harness: JsonlAgentHarness, tmp_path: Path
) -> None:
    repo = make_repo(tmp_path / "repo")
    harness.add_project(
        repo,
        validation=[
            {"repo": str(repo), "argv": [sys.executable, "-c", "raise SystemExit(2)"]}
        ],
    )
    task_id = harness.submit(repo)["task_id"]
    final = harness.wait_for(task_id, "failed", timeout_s=120)
    assert final["error"]["code"] == "agent_failed"
    assert final["retry"]["attempts_used"] == 3
    # Fix the agent self-test, then resume: a fresh recovery cycle completes.
    # This includes envelope agents (zcode), whose failed rounds announce no
    # session: resume opens a new session from the immutable plan.
    harness.set_steps(repo, implement=["report"])
    harness.config["projects"][str(repo)]["implement"]["validation"] = [
        {"repo": str(repo), "argv": [sys.executable, "-c", "print('fixed')"]}
    ]
    harness._write_config()
    services.resume_delegation(task_id)
    final = harness.wait_for(task_id, "completed", timeout_s=150)
    assert final["commits"]
    store = harness.store()
    kinds = [a["kind"] for a in store.attempts_for(task_id, "implement")]
    assert kinds[0] == "start"
    assert kinds[-1] == "resume"


def worker_crash_agent_round_adopted_and_completes(
    harness: JsonlAgentHarness, tmp_path: Path
) -> None:
    repo = make_repo(tmp_path / "repo")
    baseline = git("rev-parse", "HEAD", cwd=repo)
    # keep the first round open long enough to crash the worker inside it
    harness.add_project(repo, implement_steps=["slow_report"])
    harness.config["projects"][str(repo)]["implement"]["slow_report_s"] = 10
    harness._write_config()
    task_id = harness.submit(repo)["task_id"]
    harness.wait_for(task_id, "running", stage="implement")
    store = harness.store()
    task = wait_for_session(store, task_id)
    old_worker = task["worker_pid"]
    attempt_one = store.active_attempt(task_id, "implement")
    kill_worker(task)

    wait_worker_replaced(harness, task_id, old_worker)
    assert process_alive(old_worker) is False
    time.sleep(1.0)  # the new worker settles on adopt-vs-relaunch
    attempt = store.active_attempt(task_id, "implement")
    assert attempt["attempt_id"] == attempt_one["attempt_id"]
    assert attempt["agent_pid"] == attempt_one["agent_pid"]

    final = harness.wait_for(task_id, "completed", timeout_s=120)
    assert final["error"] is None
    head = git("rev-parse", "HEAD", cwd=repo)
    assert head != baseline
    assert final["commits"][0]["parent"] == baseline
    assert final["commits"][0]["head"] == head
    # the adopted round finished; no second implement round was launched
    assert [a["kind"] for a in store.attempts_for(task_id, "implement")] == ["start"]
    # the commit stage resumed the same native session
    assert final["session"]["id"] == fake_session_id(store, task_id)


def worker_crash_envelope_agent_commits_with_new_session(
    harness: JsonlAgentHarness, tmp_path: Path
) -> None:
    """Envelope-agent variant of the worker-crash scenario.

    The envelope CLI announces its session only at round end, and an adopted
    round's stdout belongs to the dead worker - so a crash mid-round loses the
    session handle for good. The adopted round still completes and its report
    is accepted; the commit stage then opens a fresh session whose only job is
    reporting the remaining commit messages, and the task completes instead of
    blocking on the lost session.
    """
    repo = make_repo(tmp_path / "repo")
    baseline = git("rev-parse", "HEAD", cwd=repo)
    harness.add_project(repo, implement_steps=["slow_report"])
    harness.config["projects"][str(repo)]["implement"]["slow_report_s"] = 10
    harness._write_config()
    task_id = harness.submit(repo)["task_id"]
    harness.wait_for(task_id, "running", stage="implement")
    store = harness.store()
    attempt_one = wait_for_agent_pid(store, task_id, "implement")
    task = store.get_task(task_id)
    old_worker = task["worker_pid"]
    kill_worker(task)

    wait_worker_replaced(harness, task_id, old_worker)
    assert process_alive(old_worker) is False
    time.sleep(1.0)  # the new worker settles on adopt-vs-relaunch
    attempt = store.active_attempt(task_id, "implement")
    assert attempt["attempt_id"] == attempt_one["attempt_id"]
    assert attempt["agent_pid"] == attempt_one["agent_pid"]

    final = harness.wait_for(task_id, "completed", timeout_s=150)
    assert final["error"] is None
    # the adopted implement round ran to its report; the commit stage opened a
    # brand-new session (the task session was lost with the dead worker)
    assert [a["kind"] for a in store.attempts_for(task_id, "implement")] == ["start"]
    assert [a["kind"] for a in store.attempts_for(task_id, "commit")] == ["start"]
    assert final["commits"]
    assert final["commits"][0]["parent"] == baseline
    assert final["commits"][0]["head"] == git("rev-parse", "HEAD", cwd=repo)


def plan_secret_stays_out_of_logs_store_and_show(
    harness: JsonlAgentHarness, tmp_path: Path
) -> None:
    repo = make_repo(tmp_path / "repo")
    marker = "SNOW-SECRET-" + os.urandom(6).hex()
    token = "sk-fake-" + os.urandom(8).hex()
    instruction = "SNOW-APPEND-" + os.urandom(8).hex()
    harness.add_project(repo)
    plan = f"implement the plan\nsecret marker: {marker}\ncredential: {token}\n"
    if getattr(harness, "AGENT", "") == "zcode":
        from snow_agent.core import delegation

        harness.stop_daemon()
        task_id = delegation.submit_task(
            cwd=str(repo), agent=harness.AGENT, input_text=plan, idempotency_key="snapshot",
        )["task_id"]
        result = services.append_delegation(task_id, message=instruction)
        assert result["state"] == "queued"
        harness.start_daemon()
    else:
        task_id = harness.submit(repo, plan=plan)["task_id"]
    harness.wait_for(task_id, "completed", timeout_s=120)

    # positive control: the plan snapshot holds it; the prompt only carries
    # the snapshot path, never the plan text
    assert marker in (harness.store().task_dir(task_id) / "input.md").read_text(
        encoding="utf-8"
    )
    prompt_text = harness.prompt_dump_path.read_text(encoding="utf-8")
    assert str(harness.store().task_dir(task_id) / "input.md") in prompt_text
    assert marker not in prompt_text
    assert token not in prompt_text
    if getattr(harness, "AGENT", "") == "zcode":
        assert instruction in prompt_text
        assert (harness.store().task_dir(task_id) / "addenda/0001.md").read_text() == instruction

    # daemon and worker diagnostics never carry plan content; the task
    # archive directory under logs/ holds protected task data by design, so
    # only regular log files are checked here
    log_files = [
        item for item in harness.store().logs_dir.iterdir() if item.is_file()
    ]
    assert log_files, "expected daemon/worker log files"
    for log_file in log_files:
        text = log_file.read_text(encoding="utf-8", errors="replace")
        assert marker not in text
        assert token not in text
        assert instruction not in text

    # the sqlite store (steps, blocked_detail, requests) holds no plan content
    blob = b""
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(harness.store().db_path) + suffix)
        if candidate.exists():
            blob += candidate.read_bytes()
    database_text = blob.decode("utf-8", errors="replace")
    assert marker not in database_text
    assert token not in database_text
    assert instruction not in database_text

    # the public task view carries no plan content
    dump = json.dumps(harness.show(task_id), ensure_ascii=False, default=str)
    assert marker not in dump
    assert token not in dump
    assert instruction not in dump


FREE_PROMPT = "check each repo branch and write TEST-REPORT.md"


def free_workflow_runs_prompt_without_commit(harness, tmp_path: Path) -> None:
    """Free mode runs the prompt on a dirty tree and never commits.

    Shared by codex and every JSONL target. The fake exits without reporting
    so a mistaken commit round would either block or create a commit.
    """
    repo = make_repo(tmp_path / "repo")
    baseline = git("rev-parse", "HEAD", cwd=repo)
    (repo / "scratch.txt").write_text("unrelated local edit\n", encoding="utf-8")
    harness.add_project(
        repo,
        implement_steps=["missing"],
        commit_steps=["report"],
        files=[],
        changes=[],
        validation=[],
    )
    result = harness.submit(repo, plan=FREE_PROMPT, workflow="free")
    task_id = result["task_id"]
    assert result["workflow"] == "free"
    assert result["state"] == "queued"

    final = harness.wait_for(task_id, "completed")
    assert final["workflow"] == "free"
    assert final["stage"] == "finalize"
    assert final["commits"] == []
    assert git("rev-parse", "HEAD", cwd=repo) == baseline
    assert "scratch.txt" in git("status", "--porcelain", cwd=repo)

    store = harness.store()
    assert store.attempts_for(task_id, "commit") == []
    assert store.steps_for(task_id, kind="commit_done") == []
    assert store.steps_for(task_id, kind="commit_intent") == []
    assert "commit" not in {step["stage"] for step in store.steps_for(task_id)}

    blocks = prompt_blocks(harness)
    assert len(blocks) == 1
    assert FREE_PROMPT in blocks[0]
    assert "Goal: Complete the plan" not in blocks[0]
    assert "Goal: Review the current changes" not in blocks[0]
    assert "--stage committed" not in blocks[0]
