"""CLI acceptance tests for the built-in agent's persistent sessions.

Drives ``agent run`` with a scripted adapter (no network) through the whole
session lifecycle: a finished turn persists, ``agent sessions list / show /
delete`` observe it, ``--session`` / ``--continue`` resume it with the full
prior conversation plus one fresh primer, errors surface the documented
``session_*`` codes, and the help text alone is enough to operate the
commands. The store lives under an isolated ``SNOW_AGENT_CONFIG_DIR``.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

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
            "--task", "First question about the retry logic",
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
            "--task", "Second question",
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
            1 for t in texts if t.startswith("You are the snow-agent built-in assistant")
        )
        assert primer_count == 1
        assert texts[0].startswith("You are the snow-agent built-in assistant")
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
            "--task", "Third question",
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
            "--task", "Fourth question",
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
            "--task", "one more",
            "--json",
        )
        sid2 = payload["session_id"]
        code, out, _ = cli(capsys, "agent", "sessions", "delete", sid2)
        assert code == 0
        assert f"Deleted agent session '{sid2}'." in out
    finally:
        os.chdir(monkey_cwd)


def test_run_turn_failure_writes_no_session(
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
        "--task", "doomed turn",
        "--json",
    )
    assert code == 1
    assert payload["error"]["code"] == "model_auth_failed"
    assert "session_id" not in payload
    code, payload = json_out(capsys, "agent", "sessions", "list", "--json")
    assert payload["sessions"] == []


# ---- error matrix -----------------------------------------------------------------------


def test_continue_and_session_are_mutually_exclusive(models_yaml: Path, capsys) -> None:
    code, payload = json_out(
        capsys,
        "agent", "run",
        "--config", str(models_yaml),
        "--continue",
        "--session", "s-" + "a" * 16,
        "--task", "text",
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
        "--task", "text",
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
        "--task", "text",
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
        "--task", "bound to workspace",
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
        "--task", "text",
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
        "--task", "resumed without cwd",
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
        "--task", "with the second model",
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
        "--task", "resume after removal",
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
        "--task", "resume after removal",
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
        "--task", "first holder",
        "--json",
    )
    sid = payload["session_id"]
    holder = textwrap.dedent(
        f"""
        import fcntl, os, sys, time
        fd = os.open({str(tmp_path / 'config' / 'session_locks' / (sid + '.lock'))!r},
                     os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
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
            "--task", "second process",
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
        "--task", "after release",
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
        "--task", "permission probe",
        "--json",
    )
    sid = payload["session_id"]
    config_dir = Path(os.environ["SNOW_AGENT_CONFIG_DIR"])
    db = config_dir / "agent_sessions.sqlite3"
    locks = config_dir / "session_locks"
    assert (db.stat().st_mode & 0o777) == 0o600
    assert (locks.stat().st_mode & 0o777) == 0o700
    assert ((locks / f"{sid}.lock").stat().st_mode & 0o777) == 0o600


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
            "--task", f"page question {index}",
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
