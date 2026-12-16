"""CLI acceptance tests for ``agent run --goal``.

Real agent sessions and workspace tools run with a scripted
``build_adapter`` seam (no network): the fixture hands out one scripted
adapter per constructed session (worker first, then one per reviewer
round). Deterministic checks execute real shell commands in the temporary
workspace. Sessions persist into an isolated ``SNOW_AGENT_CONFIG_DIR``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from snow_agent.cli.app import run_cli
from snow_agent.core import agent_loop, services
from snow_agent.core.model_adapter import AssistantDone, StreamDone
from snow_agent.core.model_adapter import TextDelta as AdapterTextDelta
from snow_agent.core.model_adapter import ToolCall as AdapterToolCall

KEY_MARKER = "SNOW-TEST-KEY-MARKER-9f2a"

TWO_ENTRY_YAML = """\
default_model: gpt-6-luna
models:
  - id: gpt-6-luna
    provider: openai
    protocol: openai
    base_url: https://api.example.com/v1
    model: gpt-6-luna
    api_key_file: k.env

  - id: MiniMax-M3.1-flash
    provider: minimax
    protocol: anthropic
    base_url: https://api.minimaxi.com/anthropic
    model: MiniMax-M3.1-flash
    api_key_file: k.env
"""


def cli(capsys, *args: str) -> tuple[int, str, str]:
    code = run_cli(list(args))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def json_out(capsys, *args: str) -> tuple[int, dict]:
    code, out, err = cli(capsys, *args)
    return code, json.loads(out)


# ---- fixtures -------------------------------------------------------------------


@pytest.fixture
def models_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config_dir = tmp_path / "llm"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "k.env").write_text(KEY_MARKER + "\n", encoding="utf-8")
    yaml_path = config_dir / "models.yaml"
    yaml_path.write_text(TWO_ENTRY_YAML, encoding="utf-8")
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(tmp_path / "config"))
    return yaml_path


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws


class StepAdapter:
    """Scripted adapter; each model request consumes the next step.

    Steps: ``("write", path, content)`` issues one Write tool call then a
    final answer on the next request; ``("call", name, args)`` issues an
    arbitrary tool call; ``("say", text)`` answers directly; ``("json",
    obj)`` answers with the serialized JSON object. The adapter records the
    tool schemas it was offered, the last user prompt of each request and
    any tool result that joined the history.
    """

    def __init__(self, entry: Any, steps: list[tuple[Any, ...]]) -> None:
        self.entry = entry
        self.steps = list(steps)
        self.request_no = 0
        self.schemas_seen: list[list[str]] = []
        self.prompts: list[str] = []
        self.tool_results: list[Any] = []

    @staticmethod
    def _text_of(message: Any) -> str:
        try:
            return str(message.get("content", ""))
        except Exception:  # noqa: BLE001 - neutral messages expose .parts
            return "".join(getattr(part, "text", "") for part in message.parts)

    def user_message(self, text: str) -> dict[str, Any]:
        return {"role": "user", "content": text}

    def tool_results_message(self, calls: Any, results: Any) -> list[dict[str, Any]]:
        return [
            {"role": "tool", "tool_call_id": call.call_id, "content": json.dumps(result)}
            for call, result in zip(calls, results, strict=True)
        ]

    def stream(
        self, history: Any, tools: Any, api_key: str, *, thinking: Any = None
    ) -> Any:
        self.request_no += 1
        self.schemas_seen.append([schema["name"] for schema in tools])
        messages = list(history)
        for message in reversed(messages):
            if message.get("role") == "user":
                text = self._text_of(message)
                if not self.prompts or self.prompts[-1] != text:
                    self.prompts.append(text)
                break
        if messages and messages[-1].get("role") == "tool":
            try:
                self.tool_results.append(json.loads(messages[-1]["content"]))
            except ValueError:
                self.tool_results.append(messages[-1].get("content"))
        return self._respond()

    async def _respond(self) -> Any:
        index = min(self.request_no - 1, len(self.steps) - 1)
        step = self.steps[index]
        if step[0] in ("write", "call"):
            if step[0] == "write":
                name, arguments = "Write", {"file_path": step[1], "content": step[2]}
            else:
                name, arguments = step[1], step[2]
            yield AdapterTextDelta("calling ")
            yield AdapterToolCall(call_id=f"call_{self.request_no}", name=name, arguments=arguments)
            yield AssistantDone(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": f"call_{self.request_no}",
                            "type": "function",
                            "function": {
                                "name": name,
                                "arguments": json.dumps(arguments),
                            },
                        }
                    ],
                }
            )
            yield StreamDone()
        else:
            text = step[1] if step[0] == "say" else json.dumps(step[1])
            yield AdapterTextDelta(text)
            yield AssistantDone({"role": "assistant", "content": text})
            yield StreamDone()


@pytest.fixture
def adapter_scripts(monkeypatch: pytest.MonkeyPatch):
    """Hand out one scripted adapter per constructed session, in order."""
    makers: list[Callable[[Any], Any]] = []
    made: list[StepAdapter] = []

    def install(*makers_in: Callable[[Any], Any]) -> list[StepAdapter]:
        makers.extend(makers_in)

        def factory(entry: Any, *_args: Any) -> StepAdapter:
            adapter = makers.pop(0)(entry)
            made.append(adapter)
            return adapter

        monkeypatch.setattr(agent_loop, "build_adapter", factory)
        return made

    return install


# ---- option validation ------------------------------------------------------------


def test_task_and_goal_are_mutually_exclusive(models_yaml: Path, capsys) -> None:
    code, payload = json_out(
        capsys, "agent", "run", "--task", "x", "--goal", "y", "--config", str(models_yaml), "--json"
    )
    assert code == 1
    assert payload["error"]["code"] == "invalid_arguments"


def test_task_with_goal_only_option_rejected(models_yaml: Path, capsys) -> None:
    code, payload = json_out(
        capsys, "agent", "run", "--task", "x", "--check", "true", "--config", str(models_yaml), "--json"
    )
    assert code == 1
    assert payload["error"]["code"] == "invalid_arguments"


def test_task_and_goal_both_missing_rejected(models_yaml: Path, capsys) -> None:
    code, payload = json_out(
        capsys, "agent", "run", "--config", str(models_yaml), "--json"
    )
    assert code == 1
    assert payload["error"]["code"] == "invalid_arguments"


def test_no_review_without_check_rejected(models_yaml: Path, capsys) -> None:
    code, payload = json_out(
        capsys, "agent", "run", "--goal", "x", "--no-review", "--config", str(models_yaml), "--json"
    )
    assert code == 1
    assert payload["error"]["code"] == "invalid_arguments"


def test_budget_out_of_range_rejected(models_yaml: Path, capsys) -> None:
    for extra in (
        ("--max-rounds", "99"),
        ("--max-stalls", "0"),
        ("--max-duration", "5s"),
        ("--check-timeout", "0"),
    ):
        code, payload = json_out(
            capsys, "agent", "run", "--goal", "x", *extra, "--config", str(models_yaml), "--json"
        )
        assert code == 1, extra
        assert payload["error"]["code"] == "invalid_arguments"


# ---- success paths -----------------------------------------------------------------


def test_goal_achieved_with_check_no_review(
    models_yaml: Path, workspace: Path, adapter_scripts, capsys
) -> None:
    adapter_scripts(
        lambda e: StepAdapter(
            e,
            [
                ("write", "summary.md", "created by the goal\n"),
                ("say", "wrote summary.md"),
            ],
        )
    )
    code, payload = json_out(
        capsys,
        "agent", "run",
        "--goal", "create summary.md",
        "--check", "test -s summary.md",
        "--no-review",
        "--config", str(models_yaml),
        "--cwd", str(workspace),
        "--json",
    )
    assert code == 0, payload
    goal = payload["goal"]
    assert goal["status"] == "achieved"
    assert goal["stop_reason"] == "achieved"
    assert goal["rounds_completed"] == 1
    assert goal["max_rounds"] == 8
    assert goal["checks"][0]["passed"] is True
    assert goal["checks"][0]["exit_code"] == 0
    assert goal["review"] is None
    assert any(item["path"] == "summary.md" for item in payload["files"])
    assert payload["session_id"].startswith("s-")
    # The finished worker turn was persisted like a normal run's turn.
    listing = services.agent_sessions_list(cwd=str(workspace))
    assert listing["sessions"][0]["turn_count"] == 1


def test_goal_two_checks_run_in_declared_order(
    models_yaml: Path, workspace: Path, adapter_scripts, capsys
) -> None:
    adapter_scripts(
        lambda e: StepAdapter(
            e,
            [
                ("write", "a.md", "a\n"),
                ("write", "b.md", "b\n"),
                ("say", "wrote both"),
            ],
        )
    )
    code, payload = json_out(
        capsys,
        "agent", "run",
        "--goal", "create a.md and b.md",
        "--check", "test -s a.md",
        "--check", "test -s b.md",
        "--no-review",
        "--config", str(models_yaml),
        "--cwd", str(workspace),
        "--json",
    )
    assert code == 0, payload
    goal = payload["goal"]
    assert [item["command"] for item in goal["checks"]] == [
        "test -s a.md",
        "test -s b.md",
    ]
    assert all(item["passed"] for item in goal["checks"])


def test_goal_retries_after_failed_check(
    models_yaml: Path, workspace: Path, adapter_scripts, capsys
) -> None:
    made = adapter_scripts(
        lambda e: StepAdapter(
            e,
            [
                ("write", "summary.md", "WRONG\n"),
                ("say", "wrote the wrong content"),
                ("write", "summary.md", "FIXED\n"),
                ("say", "fixed the content"),
            ],
        )
    )
    code, payload = json_out(
        capsys,
        "agent", "run",
        "--goal", "summary.md must contain FIXED",
        "--check", "grep -q FIXED summary.md",
        "--no-review",
        "--config", str(models_yaml),
        "--cwd", str(workspace),
        "--json",
    )
    assert code == 0, payload
    goal = payload["goal"]
    assert goal["status"] == "achieved" and goal["rounds_completed"] == 2
    # Round 1's failed diagnostics fed round 2's worker prompt.
    round2_prompt = made[0].prompts[1]
    assert "[Goal Round 2/8]" in round2_prompt
    assert "grep -q FIXED summary.md" in round2_prompt
    assert "exit 1" in round2_prompt


def test_text_mode_renders_goal_summary(
    models_yaml: Path, workspace: Path, adapter_scripts, capsys
) -> None:
    adapter_scripts(
        lambda e: StepAdapter(
            e,
            [
                ("write", "summary.md", "content\n"),
                ("say", "final answer text"),
            ],
        )
    )
    code, out, err = cli(
        capsys,
        "agent", "run",
        "--goal", "create summary.md",
        "--check", "test -s summary.md",
        "--no-review",
        "--config", str(models_yaml),
        "--cwd", str(workspace),
    )
    assert code == 0, err
    assert "final answer text" in out
    assert "goal: achieved (1/8 rounds" in out
    assert "check [1/1] ok (exit 0" in out
    assert "no review" not in out
    assert "files:" in out and "summary.md (created)" in out
    assert "session: s-" in out


# ---- guardrails ---------------------------------------------------------------------


def test_goal_max_rounds_guard(
    models_yaml: Path, workspace: Path, adapter_scripts, capsys
) -> None:
    adapter_scripts(
        lambda e: StepAdapter(
            e,
            [
                ("write", "r1.md", "x\n"),
                ("say", "wrote r1"),
                ("write", "r2.md", "x\n"),
                ("say", "wrote r2"),
            ],
        )
    )
    code, payload = json_out(
        capsys,
        "agent", "run",
        "--goal", "impossible goal",
        "--check", "echo run-$RANDOM >&2; exit 1",
        "--no-review",
        "--max-rounds", "2",
        "--config", str(models_yaml),
        "--cwd", str(workspace),
        "--json",
    )
    assert code == 1
    error = payload["error"]
    assert error["code"] == "goal_max_rounds_reached"
    goal = error["details"]["goal"]
    # The foreground run is over: nothing resumes the loop, so it left failed
    # (only the interactive chat keeps a stopped goal paused for /goal resume).
    assert goal["status"] == "failed"
    assert goal["stop_reason"] == "max_rounds_reached"
    assert goal["rounds_completed"] == 2
    assert goal["rounds"][-1]["round_no"] == 2
    assert error["details"]["session_id"].startswith("s-")
    assert error["details"]["files"]
    assert any("--max-rounds" in step for step in error["next_steps"])
    chat_step = next(step for step in error["next_steps"] if "agent chat" in step)
    assert "--session <id>" in chat_step and "--continue" not in chat_step


def test_goal_malformed_budget_values_rejected(models_yaml: Path, capsys) -> None:
    """A budget option that is not a valid integer / duration is the declared
    ``invalid_arguments`` with a hint naming the offending option."""
    for flag, value in (
        ("--max-rounds", "eight"),
        ("--max-stalls", "2.5"),
        ("--check-timeout", "later"),
        ("--max-duration", "soon"),
    ):
        code, payload = json_out(
            capsys,
            "agent", "run",
            "--goal", "x", flag, value, "--config", str(models_yaml), "--json",
        )
        assert code == 1, (flag, value)
        error = payload["error"]
        assert error["code"] == "invalid_arguments", (flag, value, error)
        assert flag in error["message"] and value in error["message"]
        assert any(flag in step for step in error["next_steps"])


def test_goal_max_stalls_guard(
    models_yaml: Path, workspace: Path, adapter_scripts, capsys
) -> None:
    adapter_scripts(
        lambda e: StepAdapter(e, [("say", "trying"), ("say", "trying again")])
    )
    code, payload = json_out(
        capsys,
        "agent", "run",
        "--goal", "impossible goal",
        "--check", "echo same-failure >&2; exit 1",
        "--no-review",
        "--config", str(models_yaml),
        "--cwd", str(workspace),
        "--json",
    )
    assert code == 1
    error = payload["error"]
    assert error["code"] == "goal_max_stalls_reached"
    goal = error["details"]["goal"]
    assert goal["stop_reason"] == "max_stalls_reached"
    assert goal["rounds_completed"] == 2


# ---- reviewer paths -----------------------------------------------------------------


ACHIEVED = {
    "verdict": "achieved",
    "summary": "goal met",
    "gaps": [],
    "evidence": ["summary.md"],
}


def test_goal_reviewer_achieved_without_checks(
    models_yaml: Path, workspace: Path, adapter_scripts, capsys
) -> None:
    made = adapter_scripts(
        lambda e: StepAdapter(
            e,
            [
                ("write", "summary.md", "content\n"),
                ("say", "wrote it"),
            ],
        ),
        lambda e: StepAdapter(e, [("json", ACHIEVED)]),
    )
    code, payload = json_out(
        capsys,
        "agent", "run",
        "--goal", "create summary.md",
        "--config", str(models_yaml),
        "--cwd", str(workspace),
        "--json",
    )
    assert code == 0, payload
    goal = payload["goal"]
    assert goal["status"] == "achieved" and goal["rounds_completed"] == 1
    assert goal["checks"] == []
    assert goal["review"]["verdict"] == "achieved"
    # The reviewer saw only the read-only tool schemas.
    assert made[1].schemas_seen == [["Glob", "Grep", "Read"]]
    # The reviewer turn never joined the persisted session.
    listing = services.agent_sessions_list(cwd=str(workspace))
    assert listing["sessions"][0]["turn_count"] == 1


def test_goal_reviewer_continue_then_achieved(
    models_yaml: Path, workspace: Path, adapter_scripts, capsys
) -> None:
    made = adapter_scripts(
        lambda e: StepAdapter(
            e,
            [
                ("write", "a.md", "a\n"),
                ("say", "wrote a"),
                ("write", "b.md", "b\n"),
                ("say", "wrote b"),
            ],
        ),
        lambda e: StepAdapter(
            e,
            [
                (
                    "json",
                    {
                        "verdict": "continue",
                        "summary": "b is missing",
                        "gaps": ["b.md is still missing"],
                        "evidence": [],
                    },
                )
            ],
        ),
        lambda e: StepAdapter(e, [("json", ACHIEVED)]),
    )
    code, payload = json_out(
        capsys,
        "agent", "run",
        "--goal", "create a.md and b.md",
        "--config", str(models_yaml),
        "--cwd", str(workspace),
        "--json",
    )
    assert code == 0, payload
    goal = payload["goal"]
    assert goal["rounds_completed"] == 2 and goal["status"] == "achieved"
    assert made[0].prompts[1].count("[Goal Round 2/8]") == 1
    assert "b.md is still missing" in made[0].prompts[1]


def test_goal_reviewer_blocked_stops_without_extra_round(
    models_yaml: Path, workspace: Path, adapter_scripts, capsys
) -> None:
    adapter_scripts(
        lambda e: StepAdapter(e, [("write", "a.md", "a\n"), ("say", "wrote a")]),
        lambda e: StepAdapter(
            e,
            [
                (
                    "json",
                    {
                        "verdict": "blocked",
                        "summary": "needs a human decision",
                        "gaps": ["license question"],
                        "evidence": [],
                    },
                )
            ],
        ),
    )
    code, payload = json_out(
        capsys,
        "agent", "run",
        "--goal", "ambiguous goal",
        "--config", str(models_yaml),
        "--cwd", str(workspace),
        "--json",
    )
    assert code == 1
    error = payload["error"]
    assert error["code"] == "goal_reviewer_blocked"
    goal = error["details"]["goal"]
    assert goal["stop_reason"] == "reviewer_blocked"
    assert goal["rounds_completed"] == 1


def test_goal_reviewer_write_attempt_rejected(
    models_yaml: Path, workspace: Path, adapter_scripts, capsys
) -> None:
    made = adapter_scripts(
        lambda e: StepAdapter(e, [("write", "summary.md", "content\n"), ("say", "done")]),
        lambda e: StepAdapter(
            e,
            [
                ("call", "Write", {"file_path": "evil.md", "content": "no"}),
                ("json", ACHIEVED),
            ],
        ),
    )
    code, payload = json_out(
        capsys,
        "agent", "run",
        "--goal", "create summary.md",
        "--config", str(models_yaml),
        "--cwd", str(workspace),
        "--json",
    )
    assert code == 0, payload
    assert payload["goal"]["status"] == "achieved"
    assert made[1].tool_results
    assert made[1].tool_results[0]["error"]["code"] == "tool_not_allowed"
    assert (workspace / "evil.md").exists() is False


def test_goal_reviewer_format_repair_retry(
    models_yaml: Path, workspace: Path, adapter_scripts, capsys
) -> None:
    made = adapter_scripts(
        lambda e: StepAdapter(e, [("write", "summary.md", "content\n"), ("say", "done")]),
        lambda e: StepAdapter(e, [("say", "It is fine."), ("json", ACHIEVED)]),
    )
    code, payload = json_out(
        capsys,
        "agent", "run",
        "--goal", "create summary.md",
        "--config", str(models_yaml),
        "--cwd", str(workspace),
        "--json",
    )
    assert code == 0, payload
    assert payload["goal"]["status"] == "achieved"
    # One format-repair turn ran inside the same reviewer session.
    assert made[1].request_no == 2


def test_goal_reviewer_double_parse_failure_fails(
    models_yaml: Path, workspace: Path, adapter_scripts, capsys
) -> None:
    adapter_scripts(
        lambda e: StepAdapter(e, [("say", "round one"), ("say", "round two")]),
        lambda e: StepAdapter(e, [("say", "no json 1"), ("say", "no json 1b")]),
        lambda e: StepAdapter(e, [("say", "no json 2"), ("say", "no json 2b")]),
    )
    code, payload = json_out(
        capsys,
        "agent", "run",
        "--goal", "do something",
        "--max-rounds", "4",
        "--config", str(models_yaml),
        "--cwd", str(workspace),
        "--json",
    )
    assert code == 1
    error = payload["error"]
    assert error["code"] == "goal_reviewer_failed"
    assert error["details"]["goal"]["stop_reason"] == "reviewer_failed"


def test_goal_reviewer_model_not_found(
    models_yaml: Path, workspace: Path, capsys
) -> None:
    code, payload = json_out(
        capsys,
        "agent", "run",
        "--goal", "x",
        "--reviewer-model", "does-not-exist",
        "--config", str(models_yaml),
        "--cwd", str(workspace),
        "--json",
    )
    assert code == 1
    assert payload["error"]["code"] == "model_not_found"


@pytest.mark.parametrize("goal", [False, True])
def test_stall_saves_pairs_for_new_input_without_acceptance(
    models_yaml, workspace, adapter_scripts, capsys, goal
):
    made = adapter_scripts(
        lambda e: StepAdapter(e, [
            ("write", "draft", "partial"),
            ("call", "Read", {"file_path": "missing"}),
        ]),
        lambda e: StepAdapter(e, [("say", "continued")]),
    )
    args = ["--config", str(models_yaml), "--cwd", str(workspace), "--json"]
    task = ["--goal", "draft", "--check", "touch verified"] if goal else ["--task", "draft"]
    code, payload = json_out(capsys, "agent", "run", *task, *args)
    assert code == 1 and payload["error"]["code"] == "turn_stalled"
    details = payload["error"]["details"]
    assert details["stall_reason"] == "repeated_failure"
    assert details["files"] == [{"path": "draft", "change": "created"}]
    assert details["blocked"]["blocking_reason"]
    assert details["blocked"]["confirmed_facts"]
    assert details["blocked"]["open_questions"]
    assert "Confirmed facts:" in payload["error"]["message"]
    assert "Unresolved questions:" in payload["error"]["message"]
    assert not (workspace / "verified").exists() and len(made) == 1
    if goal:
        assert details["goal"]["status"] == "failed"
        assert details["goal"]["rounds_completed"] == 0
    sid = details["session_id"]
    code, saved = json_out(capsys, "agent", "sessions", "show", sid, "--messages", "--json")
    assert code == 0 and saved["messages"][-1]["role"] == "tool"
    assert saved["messages"][-2]["progress"]["stall_reason"] == "repeated_failure"
    code, reply = json_out(capsys, "agent", "run", "--session", sid, "--task", "new", *args)
    assert code == 0 and reply["reply"] == "continued" and reply["session_id"] == sid
    assert len(made) == 2 and made[1].request_no == 1


def test_goal_recovery_delivery_runs_checks_and_review_while_blocked_skips(
    models_yaml, workspace, adapter_scripts, capsys
):
    from snow_agent.core.model_messages import AssistantDone, NeutralMessage, StreamDone, TextPart

    class RecoveringStepAdapter(StepAdapter):
        def __init__(self, entry, steps, judgments):
            super().__init__(entry, steps)
            self._judgments = list(judgments)

        async def assess_goal(self, history, api_key, *, thinking=None):
            payload = self._judgments.pop(0)
            yield AssistantDone(NeutralMessage("assistant", (TextPart(json.dumps(payload)),)))
            yield StreamDone(None)

    # Outcome 1: worker hits repeated_failure warning after writing the deliverable,
    # autonomous recovery chooses deliver -> worker delivers -> checks & reviewer run.
    deliver_judgment = {
        "step_relation": "no_new_info",
        "evidence_sufficient": True,
        "answer_complete": None,
        "new_findings": ["draft written with deliverable"],
        "new_eliminated_hypotheses": [],
        "missing_evidence": [],
        "next_action": "deliver",
        "recovery_action": "deliver",
        "focus": "Deliver the conclusion now from the written draft.",
    }
    accept_judgment = {
        "step_relation": "advancing",
        "evidence_sufficient": True,
        "answer_complete": True,
        "new_findings": [],
        "new_eliminated_hypotheses": [],
        "missing_evidence": [],
        "next_action": "accept",
        "recovery_action": "deliver",
        "focus": "",
    }
    made = adapter_scripts(
        lambda e: RecoveringStepAdapter(
            e,
            [
                ("write", "draft", "complete deliverable"),
                ("call", "Read", {"file_path": "missing"}),
                ("call", "Read", {"file_path": "missing"}),
                ("call", "Read", {"file_path": "missing"}),
                ("call", "Read", {"file_path": "missing"}),
                ("say", "Delivered after recovery using draft."),
            ],
            [
                # Repeated failure warning (3rd repeat) triggers mode="stall" recovery -> deliver!
                deliver_judgment,
                accept_judgment,
            ],
        ),
        lambda e: StepAdapter(e, [("json", ACHIEVED)]),
    )
    args = ["--config", str(models_yaml), "--cwd", str(workspace), "--json"]
    code, payload = json_out(
        capsys, "agent", "run", "--goal", "draft", "--check", "touch verified", *args
    )
    assert code == 0, payload
    assert (workspace / "verified").exists()
    assert payload["goal"]["status"] == "achieved"
    assert payload["goal"]["rounds_completed"] == 1
    assert len(made) == 2

    # Outcome 2: autonomous recovery judges blocked (no deliverable conclusion) ->
    # verification is skipped, turn_stalled returns blocked facts/questions/reason.
    (workspace / "verified").unlink()
    blocked_judgment = {
        "step_relation": "no_new_info",
        "evidence_sufficient": False,
        "answer_complete": None,
        "new_findings": ["Checked missing path; file absent"],
        "new_eliminated_hypotheses": [],
        "missing_evidence": ["Production error log is unavailable in workspace"],
        "next_action": "investigate",
        "recovery_action": "blocked",
        "blocking_reason": "Required external log does not exist locally.",
        "focus": "Ask user to provide the missing production log.",
    }
    made2 = adapter_scripts(
        lambda e: RecoveringStepAdapter(
            e,
            [("call", "Read", {"file_path": "missing"})] * 4,
            [blocked_judgment] * 4,
        ),
    )
    code2, payload2 = json_out(
        capsys, "agent", "run", "--goal", "investigate missing log",
        "--check", "touch verified", "--max-rounds", "3", *args,
    )
    assert code2 == 1
    assert payload2["error"]["code"] == "turn_stalled"
    assert not (workspace / "verified").exists()
    assert payload2["error"]["details"]["goal"]["status"] == "failed"
    assert payload2["error"]["details"]["goal"]["rounds_completed"] == 0
    blocked = payload2["error"]["details"]["blocked"]
    assert "Production error log" in blocked["open_questions"][0]
    assert "Required external log" in blocked["blocking_reason"]
    assert len(made2) == 3  # 2 from outcome 1 + 1 worker (no reviewer invoked)
