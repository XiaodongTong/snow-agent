"""Acceptance tests for credential and content hygiene.

Markers planted in argv, stdin and business output may only reappear in the
sanctioned result fields (stdout/stderr). Diagnostics logs carry correlation
id, host alias, stage, duration and error code only; the caller's pairing
credential lives solely in the owner-only configuration file and the callee's
pairing store keeps only its hash — neither ever reaches an output, a log
line or the browser-visible pairing surface.

Log lines are captured at file-descriptor level (capfd) because the logging
handler binds a stderr object created earlier in the process lifetime; fd
capture sees every byte regardless of which Python object wrote it.
"""

from __future__ import annotations

import io
import json
import logging
import sys
import types
from pathlib import Path

import pytest

from _platform_checks import assert_private
from snow_agent.cli import app as cli_app
from snow_agent.cli.app import run_cli
from snow_agent.core.config import ConfigStore

ARGV_MARKER = "SECRET-MARKER-ARGV"
STDIN_MARKER = "SECRET-MARKER-STDIN"
STDOUT_MARKER = "SECRET-MARKER-STDOUT"
STDERR_MARKER = "SECRET-MARKER-STDERR"
TOKEN_MARKER = "SNOW-TEST-PAIRING-CREDENTIAL"


class _LogBuffer:
    """In-memory view of the diagnostics log lines for one test."""

    def __init__(self, stream: io.StringIO) -> None:
        self._stream = stream

    def text(self) -> str:
        return self._stream.getvalue()

    def lines(self) -> list[str]:
        return [line for line in self.text().splitlines() if line.strip()]


@pytest.fixture
def log_capture():
    """Capture snow_agent diagnostics at INFO into a dedicated buffer.

    A fresh handler with the production formatter replaces whatever handlers
    earlier tests may have left behind (they can hold closed stream objects),
    so the assertions are deterministic regardless of capture phases.
    """
    logger = logging.getLogger("snow_agent")
    previous_level = logger.level
    previous_handlers = list(logger.handlers)
    for handler in previous_handlers:
        logger.removeHandler(handler)

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    buffer = _LogBuffer(stream)
    yield buffer

    logger.removeHandler(handler)
    for stale in list(logger.handlers):
        logger.removeHandler(stale)
    for original in previous_handlers:
        logger.addHandler(original)
    logger.setLevel(previous_level)


@pytest.fixture
def piped_stdin(monkeypatch: pytest.MonkeyPatch):
    """Replace the terminal stdin with a pipe carrying the stdin marker."""
    fake_stdin = types.SimpleNamespace(
        buffer=io.BytesIO(f"{STDIN_MARKER}\n".encode()),
        isatty=lambda: False,
    )
    monkeypatch.setattr(cli_app.sys, "stdin", fake_stdin, raising=False)
    return fake_stdin


def cli_json(capsys, *args: str) -> tuple[int, dict]:
    code = run_cli(list(args))
    captured = capsys.readouterr()
    return code, json.loads(captured.out)


def test_markers_stay_inside_the_output_fields(
    snow_config: Path,
    log_capture,
    piped_stdin,
    capfd,
) -> None:
    code = run_cli(
        [
            "exec",
            "--json",
            "--",
            sys.executable,
            "-c",
            "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read()); "
            f"sys.stdout.write({STDOUT_MARKER!r}); sys.stderr.write({STDERR_MARKER!r})",
            ARGV_MARKER,
        ]
    )
    captured = capfd.readouterr()
    assert code == 0
    payload = json.loads(captured.out)

    # The business streams are the sanctioned places for the content.
    assert STDIN_MARKER in payload["stdout"]
    assert STDOUT_MARKER in payload["stdout"]
    assert STDERR_MARKER in payload["stderr"]

    # Every other field is free of argv, stdin and business content.
    scrubbed = {k: v for k, v in payload.items() if k not in ("stdout", "stderr")}
    dump = json.dumps(scrubbed)
    for marker in (ARGV_MARKER, STDIN_MARKER, STDOUT_MARKER, STDERR_MARKER):
        assert marker not in dump

    # Diagnostics logs carry no argv, stdin or business output.
    log_lines = log_capture.lines()
    assert log_lines, "expected diagnostic log lines"
    for marker in (ARGV_MARKER, STDIN_MARKER, STDOUT_MARKER, STDERR_MARKER):
        assert marker not in log_capture.text()

    # Positive control: exec events really were logged with allowed fields.
    assert any("exec_start" in line for line in log_lines)


def test_failure_logs_carry_only_codes_not_command_content(
    snow_config: Path,
    log_capture,
    capfd,
) -> None:
    code = run_cli(["exec", "--json", "--", f"no-such-{ARGV_MARKER}-binary"])
    captured = capfd.readouterr()
    assert code == 1
    payload = json.loads(captured.out)
    assert payload["status"] == "failed"
    assert ARGV_MARKER not in json.dumps(payload)
    assert ARGV_MARKER not in log_capture.text()
    # The structured error stays generic; it never echoes the business argv.
    assert payload["error"]["code"] == "executable_not_found"
    assert ARGV_MARKER not in payload["error"]["message"]


def test_config_file_holds_only_declared_fields(
    snow_config: Path,
    capfd,
) -> None:
    run_cli(["init", "--json"])
    ConfigStore().pair_host("main", "http://192.168.1.10:8801", "cred-xyz")
    run_cli(["command", "add", "meishi", "--json", "--host", "local", "--bin", "meishi"])
    capfd.readouterr()

    raw = (snow_config / "config.json").read_text()
    document = json.loads(raw)
    assert set(document) == {"schema_version", "hosts", "commands"}
    for host in document["hosts"]:
        assert set(host) == {"name", "transport", "address", "token"}
    for command in document["commands"]:
        assert set(command) == {"name", "host", "bin", "cwd"}

    lowered = raw.lower()
    for forbidden in (
        "password",
        "secret",
        "private key",
        "begin openssh",
        "begin rsa",
        ARGV_MARKER.lower(),
        STDIN_MARKER.lower(),
    ):
        assert forbidden not in lowered


def test_pairing_credential_never_reaches_outputs_or_logs(
    snow_config: Path,
    log_capture,
    capfd,
) -> None:
    ConfigStore().pair_host("main", "http://192.168.1.10:8801", TOKEN_MARKER)

    for args in (
        ["host", "list", "--json"],
        ["host", "show", "main", "--json"],
        ["host", "list"],
        ["host", "show", "main"],
    ):
        run_cli(args)
    captured = capfd.readouterr()
    assert TOKEN_MARKER not in captured.out
    assert TOKEN_MARKER not in captured.err
    assert TOKEN_MARKER not in log_capture.text()


def test_callee_pairing_store_holds_hash_not_credential(
    snow_config: Path,
) -> None:
    from snow_agent.core.pairing import PairingStore

    store = PairingStore()
    token = store.confirm("backup", "192.168.1.5")
    # The marker-equivalent check: the plaintext credential itself is absent.
    raw = (snow_config / "pairings.json").read_text()
    assert token not in raw
    assert "token" not in json.loads(raw)["pairings"][0]


def test_log_lines_carry_only_whitelisted_fields(
    snow_config: Path,
    log_capture,
    capfd,
) -> None:
    run_cli(["exec", "--json", "--", "echo", STDOUT_MARKER])
    capfd.readouterr()
    log_lines = log_capture.lines()
    assert log_lines
    for line in log_lines:
        # Each diagnostic line is one structured event with whitelisted keys.
        assert line.startswith("snow_agent INFO ")
        parts = line.split(" ", 3)
        assert len(parts) == 4
        fields = json.loads(parts[3])
        assert set(fields) <= {"host", "transport", "cid", "duration_ms", "error_code"}
        assert STDOUT_MARKER not in line


def test_agent_session_store_and_logs_carry_no_content_or_keys(
    snow_config: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    log_capture,
    capfd,
) -> None:
    """Built-in agent sessions: user text, replies and keys never reach logs.

    The session database itself is sanctioned storage for the conversation
    (owner-only file), but diagnostics logs must stay free of the user
    message, the reply, tool content and key material — through a fresh run,
    a resumed run and the sessions listing commands.
    """
    from snow_agent.core import agent_loop
    from snow_agent.core.model_adapter import AssistantDone, StreamDone
    from snow_agent.core.model_adapter import TextDelta as AdapterTextDelta

    reply_marker = "SECRET-MARKER-REPLY"
    user_marker = "SECRET-MARKER-USER-TASK"
    key_marker = "SNOW-TEST-AGENT-KEY-MARKER"

    class ScriptedAdapter:
        def __init__(self, entry, session_id=None):
            self.entry = entry

        async def stream(self, history, tools, api_key, *, thinking=None):
            assert api_key == key_marker
            yield AdapterTextDelta(reply_marker)
            yield AssistantDone({"role": "assistant", "content": reply_marker})
            yield StreamDone()

    monkeypatch.setattr(agent_loop, "build_adapter", ScriptedAdapter)
    config_dir = tmp_path / "llm"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "k.env").write_text(key_marker + "\n", encoding="utf-8")
    (config_dir / "models.yaml").write_text(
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
    workspace = tmp_path / "ws"
    workspace.mkdir()

    code, first = cli_json(
        capfd,
        "agent", "run",
        "--config", str(config_dir / "models.yaml"),
        "--cwd", str(workspace),
        user_marker,
        "--json",
    )
    assert code == 0
    capfd.readouterr()
    sid = first["session_id"]
    assert reply_marker in first["reply"]  # the reply itself is sanctioned output

    code, _resumed = cli_json(
        capfd,
        "agent", "run",
        "--config", str(config_dir / "models.yaml"),
        "--session", sid,
        user_marker + " round two",
        "--json",
    )
    assert code == 0
    capfd.readouterr()

    for args in (
        ("agent", "sessions", "list", "--json"),
        ("agent", "sessions", "show", sid, "--messages", "--json"),
        ("agent", "sessions", "delete", sid, "--json"),
    ):
        code, _payload = cli_json(capfd, *args)
        assert code == 0
        capfd.readouterr()

    log_text = log_capture.text()
    assert log_text, "expected diagnostic log lines"
    assert "agent_session_committed" in log_text
    for marker in (user_marker, reply_marker, key_marker, STDIN_MARKER, STDOUT_MARKER):
        assert marker not in log_text

    # Private permissions on the store, the lock directory and its files.
    db = snow_config / "agent_sessions.sqlite3"
    locks = snow_config / "session_locks"
    assert_private(db, 0o600)
    assert_private(locks, 0o700)
    for lock_file in locks.iterdir():
        assert_private(lock_file, 0o600)
    for backup in snow_config.glob("agent_sessions.sqlite3.v*-backup-*"):
        assert_private(backup, 0o600)


@pytest.mark.usefixtures("stub_doctor_adapter_probes")
def test_ops_commands_never_leak_credentials(
    snow_config: Path,
    log_capture,
    capfd,
) -> None:
    """config / doctor / job surfaces stay credential-free end to end."""
    import yaml

    ConfigStore().pair_host("main", "http://192.168.1.10:8801", TOKEN_MARKER)
    ConfigStore().add_command("meishi", "local", "meishi", None)
    key_file = snow_config / "model-key.env"
    key_file.write_text(f"{TOKEN_MARKER}\n", encoding="utf-8")
    (snow_config / "models.yaml").write_text(
        yaml.safe_dump(
            {
                "models": [
                    {
                        "id": "prov/m-1",
                        "provider": "prov",
                        "protocol": "openai",
                        "base_url": "https://api.example.com/v1",
                        "model": "m-1",
                        "api_key_file": str(key_file),
                        "headers": {"X-Static-Auth": f"Bearer {TOKEN_MARKER}"},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (snow_config / "search.yaml").write_text(
        yaml.safe_dump(
            {
                "default_provider": "tavily",
                "providers": [{"id": "tavily", "api_key": TOKEN_MARKER}],
            }
        ),
        encoding="utf-8",
    )
    # A callee-side pairing store with a hashed credential.
    from snow_agent.core.pairing import PairingStore

    PairingStore().confirm("laptop", "192.168.1.20")
    # A job whose task text embeds a marker (user content, not credentials —
    # but job history must still not echo prompt bodies).
    from snow_agent.core.job_store import JobStore

    store = JobStore()
    store.ensure_schema()
    store.add_job(
        name="leaky",
        enabled=True,
        schedule_kind="interval",
        schedule_expr="1h",
        timezone="local",
        collector={"kind": "exec", "argv": [sys.executable, "-c", "print(123)"], "timeout_s": 20},
        filter_spec={"mode": "always"},
        action={"kind": "exec", "argv": [sys.executable, "-c", "pass"]},
        overlap_policy="skip",
        next_run_at=None,
    )

    capfd.readouterr()
    for args in (
        ["config", "path", "--json"],
        ["config", "path"],
        ["config", "show", "--json"],
        ["config", "show"],
        ["config", "show", "--section", "models", "--json"],
        ["config", "show", "--section", "search", "--json"],
        ["config", "show", "--section", "hosts", "--json"],
        ["doctor", "--json"],
        ["doctor"],
        ["doctor", "--only", "models,search,hosts", "--json"],
        ["job", "show", "leaky", "--json"],
        ["job", "history", "leaky", "--json"],
        ["job", "list", "--json"],
        ["daemon", "status", "--json"],
    ):
        code = run_cli(args)
        assert code == 1 or code == 0, args
        captured = capfd.readouterr()
        assert TOKEN_MARKER not in captured.out, args
        assert TOKEN_MARKER not in captured.err, args
        assert TOKEN_MARKER not in log_capture.text(), args

    # The config.json three-key contract is untouched by the ops commands.
    document = json.loads((snow_config / "config.json").read_text())
    assert set(document) == {"schema_version", "hosts", "commands"}
