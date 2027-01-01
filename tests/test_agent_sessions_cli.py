"""CLI acceptance tests for the built-in agent's persistent sessions.

Drives ``agent run`` with a scripted adapter (no network) through the whole
session lifecycle: a finished turn persists, ``agent sessions list / show /
delete`` observe it, ``--session`` / ``--continue`` resume it with the full
prior conversation plus one fresh primer, errors surface the documented
``session_*`` codes, and the help text alone is enough to operate the
commands. The store lives under an isolated ``SNOW_AGENT_CONFIG_DIR``.
"""

from __future__ import annotations

import io
import json
import os
import shlex
import subprocess
import sys
import textwrap
import threading
from pathlib import Path
from typing import Any

import pytest

from _platform_checks import assert_private
from snow_agent.core import agent_loop
from snow_agent.core.model_adapter import AssistantDone, StreamDone
from snow_agent.core.model_adapter import TextDelta as AdapterTextDelta
from test_agent_cli import TWO_ENTRY_YAML, cli, json_out


@pytest.fixture
def models_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config_dir = tmp_path / "llm"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "k.env").write_text("SNOW-TEST-KEY-MARKER-9f2a\n", encoding="utf-8")
    yaml_path = config_dir / "models.yaml"
    yaml_path.write_text(TWO_ENTRY_YAML, encoding="utf-8")
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(tmp_path / "config"))
    return yaml_path


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "notes").mkdir()
    (ws / "notes" / "a.md").write_text("# notes\n", encoding="utf-8")
    return ws


class RecordingAdapter:
    """Always finishes the turn; records every request history it saw.

    Answers are numbered by a class-wide counter so each ``agent run``
    invocation produces a distinct reply text in the persisted history.
    """

    instances: list[RecordingAdapter] = []
    counter: int = 0

    def __init__(self, entry: Any, session_id: str | None = None) -> None:
        self.entry = entry
        self.histories: list[list[Any]] = []
        RecordingAdapter.instances.append(self)

    async def stream(self, history: Any, tools: Any, api_key: str, *, thinking: Any = None):
        self.histories.append(list(history))
        RecordingAdapter.counter += 1
        answer = f"answer {RecordingAdapter.counter}"
        yield AdapterTextDelta(answer)
        yield AssistantDone({"role": "assistant", "content": answer})
        yield StreamDone()


@pytest.fixture
def recording_adapter(monkeypatch: pytest.MonkeyPatch) -> list[RecordingAdapter]:
    RecordingAdapter.instances = []
    RecordingAdapter.counter = 0
    monkeypatch.setattr(agent_loop, "build_adapter", RecordingAdapter)
    return RecordingAdapter.instances


def _history_texts(session_factory_history: list[Any]) -> list[str]:
    texts = []
    for msg in session_factory_history:
        for part in msg.parts:
            texts.append(getattr(part, "text", None) or "")
    return texts


# ---- the full lifecycle ---------------------------------------------------------------


def test_run_creates_session_and_round_trips_through_the_sessions_commands(
    models_yaml: Path, workspace: Path, recording_adapter: list, capsys
) -> None:
    monkey_cwd = os.getcwd()
    os.chdir(workspace)
    try:
        code, payload = json_out(
            capsys,
            "agent", "run",
            "--config", str(models_yaml),
            "--cwd", str(workspace),
            "First question about the retry logic",
            "--json",
        )
        assert code == 0, payload
        sid = payload["session_id"]
        assert sid.startswith("s-") and len(sid) == 18
        assert payload["model"]["id"] == "gpt-6-luna"

        # list --json shows the session bound to this workspace
        code, payload = json_out(capsys, "agent", "sessions", "list", "--json")
        assert code == 0
        assert payload["pagination"]["has_more"] is False
        sessions = payload["sessions"]
        assert [s["session_id"] for s in sessions] == [sid]
        entry = sessions[0]
        assert entry["turn_count"] == 1 and entry["message_count"] == 2
        assert entry["title"] == "First question about the retry logic"
        assert entry["summary"] == "answer 1"
        assert entry["cwd"] == str(workspace.resolve())
        assert entry["active"] is False
        assert entry["model_id"] == "gpt-6-luna"

        # text listing renders the same data
        code, out, err = cli(capsys, "agent", "sessions", "list")
        assert code == 0
        assert sid in out and "1 turns" in out and "gpt-6-luna" in out
        assert "First question about the retry logic" in out

        # show --json returns the turn summary
        code, payload = json_out(capsys, "agent", "sessions", "show", sid, "--json")
        assert code == 0
        assert payload["session"]["session_id"] == sid
        assert payload["turns"][0]["user_preview"] == "First question about the retry logic"
        assert payload["turns"][0]["reply_preview"] == "answer 1"
        assert "messages" not in payload

        # show --messages --json returns every neutral message part
        code, payload = json_out(
            capsys, "agent", "sessions", "show", sid, "--messages", "--json"
        )
        assert code == 0
        messages = payload["messages"]
        assert [m["role"] for m in messages] == ["user", "assistant"]
        assert messages[0]["parts"] == [
            {"type": "text", "text": "First question about the retry logic"}
        ]
        assert messages[1]["parts"][0]["type"] == "text"

        # --session resumes with the full prior conversation + one fresh primer
        code, payload = json_out(
            capsys,
            "agent", "run",
            "--config", str(models_yaml),
            "--session", sid,
            "Second question",
            "--json",
        )
        assert code == 0, payload
        assert payload["session_id"] == sid
        assert payload["model"]["id"] == "gpt-6-luna"
        resumed = RecordingAdapter.instances[-1].histories[0]
        texts = _history_texts(resumed)
        # exactly one primer at the head, then the persisted prior turn, then
        # the new turn: restoring never duplicates or loses the primer.
        primer_count = sum(
            1 for t in texts if t.startswith("Workspace: ")
        )
        assert primer_count == 1
        assert texts[0].startswith("You are Snow.")
        assert texts[1].startswith("Workspace: ")
        assert "First question about the retry logic" in texts
        assert "answer 1" in texts
        assert "Second question" in texts
        assert texts[-1] == "Second question"

        code, payload = json_out(capsys, "agent", "sessions", "show", sid, "--json")
        assert payload["session"]["turn_count"] == 2

        # --continue picks the workspace's latest session for the next turn
        code, payload = json_out(
            capsys,
            "agent", "run",
            "--config", str(models_yaml),
            "--continue",
            "Third question",
            "--json",
        )
        assert code == 0, payload
        assert payload["session_id"] == sid
        third = RecordingAdapter.instances[-1].histories[0]
        texts = _history_texts(third)
        assert "Second question" in texts and "answer 2" in texts and "Third question" in texts

        # text mode appends the session line
        code, out, err = cli(
            capsys,
            "agent", "run",
            "--config", str(models_yaml),
            "--session", sid,
            "Fourth question",
        )
        assert code == 0
        assert out.strip().endswith(f"session: {sid}")

        # delete removes the session entirely
        code, payload = json_out(capsys, "agent", "sessions", "delete", sid, "--json")
        assert code == 0 and payload["deleted"] is True and payload["session_id"] == sid
        code, payload = json_out(capsys, "agent", "sessions", "list", "--json")
        assert payload["sessions"] == []
        code, payload = json_out(capsys, "agent", "sessions", "show", sid, "--json")
        assert code == 1 and payload["error"]["code"] == "session_not_found"

        # text delete output
        code, payload = json_out(
            capsys,
            "agent", "run",
            "--config", str(models_yaml),
            "one more",
            "--json",
        )
        sid2 = payload["session_id"]
        code, out, _ = cli(capsys, "agent", "sessions", "delete", sid2)
        assert code == 0
        assert f"Deleted agent session '{sid2}'." in out
    finally:
        os.chdir(monkey_cwd)


def test_request_metrics_follow_assistant_steps_across_batches_and_resume(
    models_yaml, workspace, monkeypatch, capsys
):
    from snow_agent.core import agent_request_metrics
    from snow_agent.core.agent_tools import WorkspaceTools
    from snow_agent.core.model_messages import (
        NeutralMessage,
        ThinkingDelta,
        TokenUsage,
        ToolCall,
        ToolCallPart,
    )

    monkeypatch.chdir(workspace)
    now = 0
    monkeypatch.setattr(agent_request_metrics, "monotonic_ns", lambda: now * 1_000_000)

    def advance(delay):
        nonlocal now
        now += delay

    both_running = threading.Barrier(2, timeout=5, action=lambda: advance(18))

    def execute(self, name, params):
        if params["pattern"].startswith("parallel"):
            both_running.wait()
        else:
            advance(31)
        if params["pattern"] == "parallel-1":
            return {"ok": False, "error": {"code": "missing", "message": "private error"}}
        return {"ok": True, "data": []}

    monkeypatch.setattr(WorkspaceTools, "execute", execute)
    steps = iter([2, 1, 0, 0])

    class TimedAdapter(RecordingAdapter):
        async def stream(self, history, tools, api_key, *, thinking=None):
            nonlocal now
            assert all("request_metrics" not in dict(message) for message in history)
            count = next(steps)
            now += 2
            yield AdapterTextDelta("")
            if count == 2:
                now += 3
                yield ThinkingDelta("private thought")
            now += 13
            if count:
                parts = []
                for i in range(count):
                    args = {"pattern": f"parallel-{i}" if count == 2 else "private pattern"}
                    yield ToolCall(str(i), "Glob", args)
                    parts.append(ToolCallPart(str(i), "Glob", args, "{}"))
                yield AssistantDone(NeutralMessage("assistant", tuple(parts)))
            else:
                yield AdapterTextDelta("answer")
                yield AssistantDone({"role": "assistant", "content": "answer"})
            now += 17
            if count == 2:
                yield StreamDone(TokenUsage(
                    input_tokens=100, output_tokens=20, reasoning_tokens=6,
                    cached_input_tokens=0, cache_creation_input_tokens=10, provider_reported=True,
                ))
            elif count == 1:
                yield StreamDone()
            else:
                yield StreamDone(TokenUsage(output_tokens=3, provider_reported=True))

    monkeypatch.setattr(agent_loop, "build_adapter", TimedAdapter)
    run = ("agent", "run", "--config", str(models_yaml), "private task", "--json")
    code, result = json_out(capsys, *run)
    assert code == 0, result
    sid = result["session_id"]
    show = ("agent", "sessions", "show", sid, "--messages", "--json")
    code, saved = json_out(capsys, *show)
    assert code == 0
    messages = saved["messages"]
    assert [m["role"] for m in messages] == [
        "user", "assistant", "tool", "tool", "assistant", "tool", "assistant",
    ]
    assert all(("request_metrics" in m) == (m["role"] == "assistant") for m in messages)
    progress = [m["progress"] for m in messages if m["role"] == "assistant"]
    assert [step["batch"] for step in progress] == [1, 2, 2]
    assert progress[0]["failures"] == [3] and progress[-1]["answer"] == 6
    assert progress[-1]["acceptance"] == "unknown" and "private" not in json.dumps(progress)
    first, second, final = [m["request_metrics"] for m in messages if m["role"] == "assistant"]
    assert first["estimated_input_tokens"] > 0
    assert first == {
        "request_no": 1, "first_event_ms": 5, "model_ms": 35,
        "tool_batch_ms": 18, "tool_call_count": 2, "tool_error_count": 1,
        "input_tokens": 100, "output_tokens": 20, "reasoning_tokens": 6,
        "cached_input_tokens": 0, "cache_creation_input_tokens": 10,
        "estimated_input_tokens": first["estimated_input_tokens"], "context_window": None,
    }
    assert second["request_no"] == 2
    assert (second["first_event_ms"], second["model_ms"]) == (15, 32)
    assert second["tool_batch_ms"] == 31
    assert second["tool_call_count"] == 1 and second["tool_error_count"] == 0
    assert all(second[name] is None for name in (
        "input_tokens", "output_tokens", "cached_input_tokens",
        "cache_creation_input_tokens", "reasoning_tokens",
    ))
    assert final["request_no"] == 3 and final["first_event_ms"] == 15
    assert final["tool_call_count"] == final["tool_batch_ms"] == 0
    assert final["input_tokens"] is None and final["output_tokens"] == 3
    code, resumed = json_out(capsys, *run, "--session", sid)
    assert code == 0, resumed
    code, saved = json_out(capsys, *show)
    assert saved["messages"][:-2] == messages
    code, limited = json_out(capsys, *show, "--limit", "1")
    last, = limited["messages"]
    assert last["turn_no"] == 2 and last["request_metrics"]["request_no"] == 1
    assert last["progress"]["scope"] == 7 and last["progress"]["answer"] == 8


def test_run_turn_failure_preserves_input_outside_committed_messages(
    models_yaml: Path, workspace: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    from snow_agent.core.errors import SnowError

    class FailingAdapter:
        def __init__(self, entry, session_id=None):
            self.entry = entry

        async def stream(self, history, tools, api_key, *, thinking=None):
            raise SnowError("model_auth_failed", "rejected", ("Check the key.",))
            yield None  # pragma: no cover - the raise happens first

    monkeypatch.setattr(agent_loop, "build_adapter", FailingAdapter)
    code, payload = json_out(
        capsys,
        "agent", "run",
        "--config", str(models_yaml),
        "--cwd", str(workspace),
        "doomed turn",
        "--json",
    )
    assert code == 1
    assert payload["error"]["code"] == "model_auth_failed"
    assert "session_id" not in payload
    code, payload = json_out(capsys, "agent", "sessions", "list", "--json")
    row, = payload["sessions"]
    assert row["title"] == "doomed turn" and row["turn_count"] == row["message_count"] == 0
    show = ("agent", "sessions", "show", row["session_id"])
    code, saved = json_out(capsys, *show, "--messages", "--json")
    assert code == 0 and saved["messages"] == saved["turns"] == []
    assert saved["unfinished"]["user_preview"] == "doomed turn"
    assert saved["unfinished"]["state"] == "failed"
    assert saved["unfinished"]["error_code"] == "model_auth_failed"
    code, text, _ = cli(capsys, *show)
    assert code == 0 and "unfinished: failed [model_auth_failed]" in text


@pytest.mark.parametrize("extra", [(), ("also verify",)])
def test_run_continues_failed_tool_turn_once(models_yaml, workspace, monkeypatch, capsys, extra):
    from snow_agent.core.errors import SnowError
    from snow_agent.core.model_messages import NeutralMessage, ToolCall, ToolCallPart

    requests = []

    class InterruptedAdapter(RecordingAdapter):
        async def stream(self, history, tools, api_key, *, thinking=None):
            requests.append(list(history))
            if len(requests) == 1:
                args = {"file_path": "saved.txt", "content": "once"}
                yield ToolCall("write", "Write", args)
                yield AssistantDone(NeutralMessage("assistant", (
                    ToolCallPart("write", "Write", args, json.dumps(args)),
                )))
                yield StreamDone()
            elif len(requests) == 2:
                yield AdapterTextDelta("progress before failure")
                raise SnowError("model_request_failed", "failed")
            else:
                yield AdapterTextDelta("finished")
                yield AssistantDone({"role": "assistant", "content": "finished"})
                yield StreamDone()

    monkeypatch.setattr(agent_loop, "build_adapter", InterruptedAdapter)
    run = ("agent", "run", "--config", str(models_yaml), "--cwd", str(workspace), "--json")
    code, result = json_out(capsys, *run, "first task")
    assert code == 1, result
    sid = result["error"]["details"]["session_id"]
    show = ("agent", "sessions", "show", sid, "--messages", "--json")
    code, result = json_out(capsys, *show)
    assert code == 0 and result["unfinished"]["reply_preview"] == "progress before failure"
    assert result["unfinished"]["tool_call_count"] == 1
    assert result["session"]["summary"] == "progress before failure"
    (workspace / "saved.txt").write_text("external edit")
    target = ("--session", sid) if extra else ("--continue",)
    if not extra:
        monkeypatch.setattr("sys.stdin", io.StringIO())
    code, result = json_out(capsys, *run, *target, *extra)
    assert code == 0, result
    assert result["files"] == [{"path": "saved.txt", "change": "created"}]
    assert (workspace / "saved.txt").read_text() == "external edit"
    assert len(requests) == 3 and sum(m.role == "tool" for m in requests[-1]) == 1
    if extra:
        assert requests[-1][-1].display_text() == extra[0]
    code, result = json_out(capsys, *show)
    assert code == 0 and "unfinished" not in result
    assert result["session"]["title"] == result["turns"][0]["user_preview"] == "first task"
    assert result["session"]["turn_count"] == 1
    assert [m["role"] for m in result["messages"]] == [
        "user", "assistant", "tool", "assistant", *(["user"] if extra else []), "assistant",
    ]


# ---- error matrix -----------------------------------------------------------------------


def test_continue_and_session_are_mutually_exclusive(models_yaml: Path, capsys) -> None:
    code, payload = json_out(
        capsys,
        "agent", "run",
        "--config", str(models_yaml),
        "--continue",
        "--session", "s-" + "a" * 16,
        "text",
        "--json",
    )
    assert code == 1
    assert payload["error"]["code"] == "invalid_arguments"
    assert any("--continue" in step for step in payload["error"]["next_steps"])


def test_unknown_session_id_returns_session_not_found(models_yaml: Path, capsys) -> None:
    missing = "s-" + "b" * 16
    code, payload = json_out(
        capsys,
        "agent", "run",
        "--config", str(models_yaml),
        "--session", missing,
        "text",
        "--json",
    )
    assert code == 1
    assert payload["error"]["code"] == "session_not_found"
    code, payload = json_out(
        capsys, "agent", "sessions", "show", missing, "--json"
    )
    assert payload["error"]["code"] == "session_not_found"
    # malformed ids never reach a lock file name
    code, payload = json_out(
        capsys, "agent", "sessions", "show", "../../etc/passwd", "--json"
    )
    assert payload["error"]["code"] == "session_not_found"


def test_continue_without_history_in_workspace_returns_session_not_found(
    models_yaml: Path, workspace: Path, capsys
) -> None:
    code, payload = json_out(
        capsys,
        "agent", "run",
        "--config", str(models_yaml),
        "--cwd", str(workspace),
        "--continue",
        "text",
        "--json",
    )
    assert code == 1
    assert payload["error"]["code"] == "session_not_found"
    assert any("--continue" in step for step in payload["error"]["next_steps"])


def test_session_with_mismatched_cwd_is_refused(
    models_yaml: Path, workspace: Path, recording_adapter: list, capsys
) -> None:
    code, payload = json_out(
        capsys,
        "agent", "run",
        "--config", str(models_yaml),
        "--cwd", str(workspace),
        "bound to workspace",
        "--json",
    )
    sid = payload["session_id"]
    other = workspace.parent / "other"
    other.mkdir()
    code, payload = json_out(
        capsys,
        "agent", "run",
        "--config", str(models_yaml),
        "--session", sid,
        "--cwd", str(other),
        "text",
        "--json",
    )
    assert code == 1
    assert payload["error"]["code"] == "session_cwd_mismatch"
    assert payload["error"]["details"]["bound_cwd"] == str(workspace.resolve())
    # omitting --cwd reopens the session in its bound workspace
    code, payload = json_out(
        capsys,
        "agent", "run",
        "--config", str(models_yaml),
        "--session", sid,
        "resumed without cwd",
        "--json",
    )
    assert code == 0 and payload["session_id"] == sid


def test_removed_model_falls_back_to_the_default_with_a_note(
    models_yaml: Path, workspace: Path, recording_adapter: list, capsys
) -> None:
    code, payload = json_out(
        capsys,
        "agent", "run",
        "--config", str(models_yaml),
        "--cwd", str(workspace),
        "--model", "MiniMax-M3.1-flash",
        "with the second model",
        "--json",
    )
    assert code == 0
    sid = payload["session_id"]
    assert payload["model"]["id"] == "MiniMax-M3.1-flash"

    # The second model disappears from models.yaml.
    models_yaml.write_text(
        TWO_ENTRY_YAML.split("models:")[0] + "models:\n", encoding="utf-8"
    )
    code, payload = json_out(
        capsys,
        "agent", "run",
        "--config", str(models_yaml),
        "--session", sid,
        "resume after removal",
        "--json",
    )
    assert code == 1  # the emptied config is invalid; the session is untouched
    assert payload["error"]["code"] == "model_config_invalid"

    # Restore a config where the old model is gone but a default remains.
    models_yaml.write_text(
        """\
default_model: gpt-6-luna
models:
  - id: gpt-6-luna
    provider: openai
    protocol: openai
    base_url: https://api.example.com/v1
    model: gpt-6-luna
    api_key_file: k.env
""",
        encoding="utf-8",
    )
    code, payload = json_out(
        capsys,
        "agent", "run",
        "--config", str(models_yaml),
        "--session", sid,
        "resume after removal",
        "--json",
    )
    assert code == 0
    assert payload["model"]["id"] == "gpt-6-luna"
    assert payload["model_fallback_from"] == "MiniMax-M3.1-flash"


def test_in_use_session_refuses_a_second_process(
    models_yaml: Path, workspace: Path, tmp_path: Path, recording_adapter: list, capsys
) -> None:
    code, payload = json_out(
        capsys,
        "agent", "run",
        "--config", str(models_yaml),
        "--cwd", str(workspace),
        "first holder",
        "--json",
    )
    sid = payload["session_id"]
    holder = textwrap.dedent(
        f"""
        import os, sys, time
        from snow_agent.core.platform_locks import lock_fd
        fd = os.open({str(tmp_path / 'config' / 'session_locks' / (sid + '.lock'))!r},
                     os.O_CREAT | os.O_RDWR, 0o600)
        assert lock_fd(fd, blocking=False)
        os.ftruncate(fd, 0)
        os.write(fd, ('{{"pid": %d, "mode": "chat"}}' % os.getpid()).encode())
        sys.stderr.write("held\\n"); sys.stderr.flush()
        time.sleep(60)
        """
    )
    proc = subprocess.Popen([sys.executable, "-c", holder], stderr=subprocess.PIPE)
    try:
        proc.stderr.readline()
        code, payload = json_out(
            capsys,
            "agent", "run",
            "--config", str(models_yaml),
            "--session", sid,
            "second process",
            "--json",
        )
        assert code == 1
        assert payload["error"]["code"] == "session_in_use"
        assert payload["error"]["details"]["holder_mode"] == "chat"
        code, payload = json_out(capsys, "agent", "sessions", "list", "--json")
        assert payload["sessions"][0]["active"] is True
        code, payload = json_out(capsys, "agent", "sessions", "delete", sid, "--json")
        assert payload["error"]["code"] == "session_in_use"
    finally:
        proc.kill()
        proc.wait()
    # After the holder dies the session is usable again.
    code, payload = json_out(
        capsys,
        "agent", "run",
        "--config", str(models_yaml),
        "--session", sid,
        "after release",
        "--json",
    )
    assert code == 0 and payload["session_id"] == sid


# ---- permissions and hygiene ------------------------------------------------------------


def test_store_files_and_locks_have_private_permissions(
    models_yaml: Path, workspace: Path, recording_adapter: list, capsys
) -> None:
    code, payload = json_out(
        capsys,
        "agent", "run",
        "--config", str(models_yaml),
        "--cwd", str(workspace),
        "permission probe",
        "--json",
    )
    sid = payload["session_id"]
    config_dir = Path(os.environ["SNOW_AGENT_CONFIG_DIR"])
    db = config_dir / "agent_sessions.sqlite3"
    locks = config_dir / "session_locks"
    assert_private(db, 0o600)
    assert_private(locks, 0o700)
    assert_private((locks / f"{sid}.lock"), 0o600)


def test_listing_an_empty_config_dir_is_offline_and_creates_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(tmp_path / "config"))
    code, out, err = cli(capsys, "agent", "sessions", "list")
    assert code == 0
    assert "No agent sessions found." in out
    assert "next: snow-agent agent chat" in out
    code, payload = json_out(capsys, "agent", "sessions", "list", "--json")
    assert code == 0
    assert payload["sessions"] == [] and payload["pagination"]["next_cursor"] is None
    assert not (tmp_path / "config" / "agent_sessions.sqlite3").exists()


def test_listing_pagination_next_line_is_a_complete_command(
    models_yaml: Path, workspace: Path, recording_adapter: list, capsys
) -> None:
    for index in range(3):
        os.chdir(workspace)
        code, payload = json_out(
            capsys,
            "agent", "run",
            "--config", str(models_yaml),
            f"page question {index}",
            "--json",
        )
        assert code == 0
    code, payload = json_out(capsys, "agent", "sessions", "list", "--limit", "2", "--json")
    assert payload["pagination"]["has_more"] is True
    assert payload["pagination"]["next_cursor"]
    code, out, _ = cli(capsys, "agent", "sessions", "list", "--limit", "2")
    marker = "next: snow-agent agent sessions list --cursor"
    assert marker in out
    command = "snow-agent agent sessions list --cursor" + out.split(marker, 1)[1]
    args = shlex.split(command.strip().splitlines()[0].strip())
    assert args[0:4] == ["snow-agent", "agent", "sessions", "list"]
    # The derived next-page command runs as shown (text mode) and paginates.
    code, next_out, next_err = cli(capsys, *args[1:])
    assert code == 0, next_err
    assert "page question 0" in next_out
    assert "--cursor" not in next_out  # last page: no further cursor


# ---- help-driven discoverability -----------------------------------------------------------


def test_sessions_commands_are_operable_from_help_alone(
    tmp_path: Path, snow_config: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """Only the help is read: derive and run the shown example offline."""
    from snow_agent.core.capabilities import find_command

    monkeypatch.chdir(tmp_path)
    group_code, group_out, _ = cli(capsys, "agent", "sessions", "--help")
    assert group_code == 0
    for name in ("list", "show", "delete"):
        assert name in group_out
    list_decl = find_command(("agent", "sessions", "list"))
    example = shlex.split(list_decl.examples[0])[1:]
    code, out, err = cli(capsys, *example)
    assert code == 0, out + err
    assert "No agent sessions found." in out
    # The shown next steps of the empty listing lead back into agent commands.
    assert "next: snow-agent agent chat" in out


def test_session_wording_never_leaks_into_task_commands(
    models_yaml: Path, workspace: Path, recording_adapter: list, capsys
) -> None:
    """Task help keeps meaning delegated tasks; session help never says task list."""
    code, out, _ = cli(capsys, "task", "list", "--help")
    assert code == 0
    assert "agent sessions" not in out
    code, out, _ = cli(capsys, "agent", "sessions", "list", "--help")
    assert code == 0
    assert "task list" not in out
    code, out, _ = cli(capsys, "agent", "run", "--help")
    assert code == 0
    assert "task list" not in out


@pytest.mark.parametrize(
    ("name", "before", "command", "after", "change"),
    [
        ("win.ini", b"owner=ops\r\nmode=old\r\n", "sed 's/old/new/' win.ini > tmp && mv tmp win.ini",
         b"owner=ops\r\nmode=new\r\n", "modified"),
        ("note.txt", b"retain", "printf done > note.txt", b"done", "modified"),
        ("new.txt", None, "printf new > new.txt", b"new", "created"),
        ("keep.txt", b"same", "printf same > keep.txt", b"same", None),
    ],
)
def test_bash_changes_in_unborn_repo_match_run_and_session(
    models_yaml, workspace, monkeypatch, capsys, name, before, command, after, change
):
    from test_agent_goal_cli import StepAdapter

    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    target = workspace / name
    steps = [("call", "Bash", {"command": command}), ("say", "done")]
    monkeypatch.setattr(agent_loop, "build_adapter", lambda entry, *_: StepAdapter(entry, steps))
    args = ("agent", "run", "--config", str(models_yaml), "--cwd", str(workspace), "run")
    for structured in (True, False):
        if before is not None:
            target.write_bytes(before)
        else:
            target.unlink(missing_ok=True)
        if structured:
            code, result = json_out(capsys, *args, "--json")
            assert code == 0, result
            expected = [{"path": name, "change": change}] if change else []
            assert result["files"] == expected
            code, saved = json_out(
                capsys, "agent", "sessions", "show", result["session_id"], "--json"
            )
            assert code == 0
            assert saved["turns"][0]["files"] == expected
        else:
            code, output, _ = cli(capsys, *args)
            assert code == 0
            assert (f"  {name} ({change})" if change else "no files changed") in output
        assert target.read_bytes() == after


def test_incomplete_shell_coverage_survives_session_show(models_yaml, workspace, monkeypatch, capsys):
    from test_agent_goal_cli import StepAdapter

    steps = [("call", "Bash", {"command": "git --version"}), ("say", "done")]
    monkeypatch.setattr(agent_loop, "build_adapter", lambda entry, *_: StepAdapter(entry, steps))
    args = ("agent", "run", "--config", str(models_yaml), "--cwd", str(workspace), "run")
    code, result = json_out(capsys, *args, "--json")
    assert code == 0 and result["files"] == [] and result["files_incomplete"] is True
    code, saved = json_out(capsys, "agent", "sessions", "show", result["session_id"], "--json")
    assert code == 0
    assert saved["turns"][0]["files"] == []
    assert saved["turns"][0]["files_incomplete"] is True
    code, out, _ = cli(capsys, *args)
    assert code == 0 and "File list may be incomplete" in out and "no files changed" not in out
