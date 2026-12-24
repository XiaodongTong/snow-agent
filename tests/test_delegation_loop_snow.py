"""Real daemon, Worker, Snow CLI and Bash tool with a loopback model."""

import json
import shlex
import sys

import pytest

from snow_agent.core import services
from snow_agent.core.agent_session_store import SessionStore
from test_agent_first_run_e2e import LocalEndpoints, _chat_env, _sse_delta
from test_agent_interrupt_e2e import BashTurnEndpoints, _wait_pid_files, _wait_pid_gone
from test_agent_model_recovery import QuotaEndpoint
from test_delegation_loop import git, make_repo
from test_delegation_loop import harness as harness

pytestmark = [pytest.mark.e2e, pytest.mark.e2e_delegation]


class CodingEndpoint(LocalEndpoints):
    def chat_stream_chunks(self, body):
        last = body["messages"][-1]
        if last["role"] == "tool":
            return super().chat_stream_chunks(body)
        if "--stage implemented" in last["content"]:
            stage = "implemented"
            setup = "printf 'ok' > result.txt && test -s result.txt && "
            evidence = {
                "schema_version": 1,
                "summary": "created result",
                "tests": "test -s result.txt",
                "tests_passed": True,
                "no_change": False,
                "plan_adjustments": "none",
            }
        else:
            stage = "committed"
            setup = ""
            evidence = {"schema_version": 1, "commit_message": "Add result"}
        command = (
            setup + f'echo {shlex.quote(json.dumps(evidence))} > "$SNOW_TASK_DIR/{stage}.json"'
            f' && {shlex.quote(sys.executable)} -m snow_agent task report "$SNOW_TASK_ID"'
            f' --stage {stage} --evidence-file "$SNOW_TASK_DIR/{stage}.json"'
        )
        return [
            _sse_delta(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": f"call-{stage}",
                            "type": "function",
                            "function": {
                                "name": "Bash",
                                "arguments": json.dumps({"command": command}),
                            },
                        }
                    ]
                }
            ),
            _sse_delta({}, finish_reason="tool_calls"),
            "data: [DONE]\n\n",
        ]


def _configure(deployment, endpoint):
    _chat_env(deployment.config_dir, endpoint)
    path = deployment.config_dir / "models.yaml"
    path.write_text(
        path.read_text().replace(
            "default_model: e2e/e2e-chat-model",
            "default_model: e2e/selected\ndefault_thinking: {kind: effort, effort: high}",
        )
        + """\
        reasoning: true
        reasoning_options:
          - {type: effort, values: [low, high]}
      - id: selected
        reasoning: true
        reasoning_options:
          - {type: effort, values: [low, high]}
"""
    )


def _submit(deployment, repo, **options):
    result = services.submit_delegation(
        cwd=str(repo), agent="snow", task="finish this\n第二行", title="Snow test", **options
    )
    final = deployment.wait_for(result["task_id"], ("completed", "failed", "blocked"))
    assert final["state"] == "completed", final
    return final["session"]


def test_snow_coding_reports_and_resumes_with_saved_selection(harness, tmp_path):
    repo = make_repo(tmp_path / "repo")
    endpoint = CodingEndpoint()
    try:
        _configure(harness, endpoint)
        session = _submit(harness, repo)
        assert git("log", "-1", "--format=%s", cwd=repo) == "Add result"
        assert git("show", "HEAD:result.txt", cwd=repo) == "ok"
        assert session["native_viewer"] == f"snow-agent agent sessions show {session['id']}"
        saved = SessionStore().load_session(session["id"])
        assert saved.turn_count == 2 and saved.model_id == "e2e/selected"
        assert len(endpoint.chat_requests) == 4
        for request in endpoint.chat_requests:
            assert request["model"] == "selected" and request["reasoning_effort"] == "high"
        messages = endpoint.chat_requests[-1]["messages"]
        prompts = [m["content"] for m in messages if m["role"] == "user"]
        assert sum("--stage implemented" in prompt for prompt in prompts) == 1
        assert sum("--stage committed" in prompt for prompt in prompts) == 1
    finally:
        endpoint.stop()


def test_snow_free_override_and_pending_retry(harness, tmp_path):
    repo = make_repo(tmp_path / "repo")
    endpoint = QuotaEndpoint(after="0", error={"code": "insufficient_quota"})
    try:
        _configure(harness, endpoint)
        session = _submit(
            harness, repo, workflow="free", model="e2e/e2e-chat-model", reasoning="low"
        )
        assert (repo / "runs").read_text() == "once\n"
        assert git("log", "-1", "--format=%s", cwd=repo) == "init"
        assert len(endpoint.chat_requests) == 3
        assert endpoint.chat_requests[1] == endpoint.chat_requests[2]
        assert endpoint.chat_requests[0]["messages"][-1]["content"].startswith(
            "finish this\n第二行"
        )
        assert endpoint.chat_requests[0]["model"] == "e2e-chat-model"
        assert endpoint.chat_requests[0]["reasoning_effort"] == "low"
        assert SessionStore().load_session(session["id"]).pending is None
        assert services.delegate_models("snow")["default"]["reasoning"] == "high"
    finally:
        endpoint.stop()


def test_snow_cancel_stops_tool_process_group(harness, tmp_path):
    repo = make_repo(tmp_path / "repo")
    endpoint = BashTurnEndpoints()
    try:
        _configure(harness, endpoint)
        result = services.submit_delegation(
            cwd=str(repo), agent="snow", workflow="free", task="start tool", title="Cancel"
        )
        shell, child = _wait_pid_files(repo)
        services.cancel_delegation(result["task_id"])
        harness.wait_for(result["task_id"], "cancelled", timeout_s=20)
        _wait_pid_gone(shell)
        _wait_pid_gone(child)
    finally:
        endpoint.stop()


@pytest.mark.parametrize("adopt", [False, True])
def test_live_instruction_during_bash_keeps_attempt(harness, tmp_path, adopt):
    import os
    import signal
    import time

    from snow_agent.core import task_ipc
    from snow_agent.core.errors import SnowError

    class SteerEndpoint(CodingEndpoint):
        def chat_stream_chunks(self, body):
            if len(self.chat_requests) == 1:
                command = ('touch "$SNOW_TASK_DIR/ready" && '
                           'while ! test -f "$SNOW_TASK_DIR/go"; do sleep 0.05; done')
                return [
                    _sse_delta({"tool_calls": [{
                        "index": 0, "id": "call-wait", "type": "function",
                        "function": {"name": "Bash", "arguments": json.dumps({"command": command})},
                    }]}),
                    _sse_delta({}, finish_reason="tool_calls"), "data: [DONE]\n\n",
                ]
            if "only test changes" in body["messages"][-1]["content"]:
                return super().chat_stream_chunks(self.chat_requests[0])
            return super().chat_stream_chunks(body)

    repo = make_repo(tmp_path / "repo")
    endpoint = SteerEndpoint()
    try:
        _configure(harness, endpoint)
        task_id = services.submit_delegation(
            cwd=str(repo), agent="snow", task="finish this", title="Steer",
        )["task_id"]
        store = harness.store()
        directory = store.task_dir(task_id)
        deadline = time.monotonic() + 30
        while not (directory / "ready").exists():
            assert time.monotonic() < deadline, harness.show(task_id)
            time.sleep(0.03)
        first = store.active_attempt(task_id, "implement")
        if adopt:
            from test_delegation_recovery import kill_worker, wait_worker_replaced

            task = store.get_task(task_id)
            kill_worker(task)
            wait_worker_replaced(harness, task_id, task["worker_pid"])
        # Freeze polling so the early report deterministically precedes Steer.
        pid = store.get_task(task_id)["worker_pid"]
        os.kill(pid, signal.SIGSTOP)
        try:
            services.append_delegation(task_id, message="only test changes")
            with pytest.raises(SnowError) as err:
                task_ipc.submit_local_report(task_id, "implemented", summary="too early")
            assert err.value.code == "addendum_pending"
        finally:
            os.kill(pid, signal.SIGCONT)
        while not store.steps_for(task_id, "addendum_applied"):
            assert time.monotonic() < deadline, harness.show(task_id)
            time.sleep(0.03)
        assert store.active_attempt(task_id, "implement")["agent_pid"] == first["agent_pid"]
        (directory / "go").touch()
        final = harness.wait_for(task_id, ("completed", "failed"), timeout_s=35)
        assert final["state"] == "completed"
        assert "only test changes" in endpoint.chat_requests[1]["messages"][-1]["content"]
        assert store.steps_for(task_id, "addendum_applied")[0]["detail"]["mode"] == "steer"
        assert [(a["kind"], a["state"]) for a in store.attempts_for(task_id, "implement")] == [
            ("start", "done"),
        ]
    finally:
        endpoint.stop()


def test_snow_instruction_before_start(harness, tmp_path):
    from snow_agent.core import delegation

    repo = make_repo(tmp_path / "repo")
    endpoint = CodingEndpoint()
    try:
        _configure(harness, endpoint)
        harness.stop_daemon()
        task_id = delegation.submit_task(
            cwd=str(repo), agent="snow", input_text="plan", idempotency_key="queued",
        )["task_id"]
        services.append_delegation(task_id, message="extra tests")
        harness.start_daemon()
        final = harness.wait_for(task_id, ("completed", "failed"), timeout_s=35)
        assert final["state"] == "completed"
        prompt = endpoint.chat_requests[0]["messages"][-1]["content"]
        assert prompt.index("extra tests") < prompt.index("Snow report (required)")
        assert [s["detail"]["mode"] for s in harness.store().steps_for(
            task_id, "addendum_applied",
        )] == ["prompt"]
    finally:
        endpoint.stop()
