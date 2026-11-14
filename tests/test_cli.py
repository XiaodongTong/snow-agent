"""Baseline tests for the CLI layer: help, JSON structure and exit codes."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from snow_agent.cli.app import run_cli
from snow_agent.entrypoints.cli import main

FAKE_SSH = """\
#!/bin/sh
while [ "$#" -gt 0 ]; do
  case "$1" in
    --) shift; break ;;
    *) shift ;;
  esac
done
dest=$1; shift
case "${FAKE_SSH_MODE:-run}" in
  exit255) exit 255 ;;
  *) sh -c "$1" ;;
esac
exit $?
"""


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(tmp_path / "config"))
    return tmp_path / "config"


@pytest.fixture
def fake_ssh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "ssh"
    script.write_text(FAKE_SSH)
    script.chmod(stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")


def cli(capsys, *args: str) -> tuple[int, str, str]:
    code = run_cli(list(args))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def json_out(capsys, *args: str) -> tuple[int, dict]:
    code, out, _ = cli(capsys, *args)
    return code, json.loads(out)


# ---- help ------------------------------------------------------------------


def test_no_arguments_degrades_to_root_help(capsys) -> None:
    code = main([])
    out = capsys.readouterr().out
    assert code == 0
    assert "QUICK PATH" in out
    assert "host add" in out


def test_root_help_and_layered_help(capsys) -> None:
    code, out, _ = cli(capsys, "--help")
    assert code == 0
    assert "SUBCOMMANDS" in out
    code, out, _ = cli(capsys, "host", "--help")
    assert code == 0
    assert "add" in out and "test" in out and "remove" in out
    code, out, _ = cli(capsys, "host", "add", "--help")
    assert code == 0
    assert "--ssh SSH_DESTINATION" in out
    assert "EXAMPLES" in out and "OUTPUT" in out and "ERRORS" in out


def test_help_command_is_offline_json(capsys) -> None:
    code, payload = json_out(capsys, "help", "command", "add", "--format", "json")
    assert code == 0
    assert payload["kind"] == "capability"
    assert payload["path"] == ["command", "add"]
    assert payload["usage"] == "snow-agent command add NAME --host HOST --bin EXECUTABLE"
    assert any(opt["flag"] == "--bin" and opt["required"] for opt in payload["options"])
    assert payload["examples"]


def test_planned_command_returns_structured_error(capsys) -> None:
    code, payload = json_out(capsys, "job", "list", "--json")
    assert code == 1
    assert payload["ok"] is False
    assert payload["error"]["code"] == "not_available"


def test_unknown_command_returns_structured_error(capsys) -> None:
    code, payload = json_out(capsys, "no-such-thing", "--json")
    assert code == 1
    assert payload["error"]["code"] == "unknown_command"


# ---- exit code semantics ----------------------------------------------------


def test_local_exec_json_contract(capsys, config: Path) -> None:
    code, payload = json_out(capsys, "exec", "--json", "--", "echo", "hi")
    assert code == 0
    assert payload["schema_version"] == 1
    assert payload["host"] == "local"
    assert payload["status"] == "completed"
    assert payload["execution"] == "finished"
    assert payload["exit_code"] == 0
    assert payload["transport_exit_code"] is None
    assert payload["stdout"] == "hi\n"
    assert payload["stderr"] == ""
    assert payload["output_complete"] is True
    assert isinstance(payload["duration_ms"], int)
    assert payload["error"] is None


def test_business_exit_code_is_preserved(capsys, config: Path) -> None:
    code, payload = json_out(capsys, "exec", "--json", "--", "/bin/sh", "-c", "exit 5")
    assert code == 5
    assert (payload["status"], payload["execution"], payload["exit_code"]) == (
        "failed",
        "finished",
        5,
    )


def test_snow_failure_exits_one(capsys, config: Path) -> None:
    code, payload = json_out(capsys, "exec", "--host", "ghost", "--json", "--", "true")
    assert code == 1
    assert (payload["status"], payload["execution"], payload["exit_code"]) == (
        "failed",
        "not_started",
        None,
    )
    assert payload["error"]["code"] == "host_not_found"


def test_unknown_outcome_exits_two(capsys, config: Path, fake_ssh: None) -> None:
    code, _, _ = cli(capsys, "host", "add", "main", "--ssh", "fake-target")
    assert code == 0
    os.environ["FAKE_SSH_MODE"] = "exit255"
    try:
        code, payload = json_out(capsys, "exec", "--host", "main", "--json", "--", "true")
    finally:
        del os.environ["FAKE_SSH_MODE"]
    assert code == 2
    assert (payload["status"], payload["execution"], payload["exit_code"]) == (
        "unknown",
        "unknown",
        None,
    )


def test_missing_target_argv_is_usage_error(capsys, config: Path) -> None:
    code, payload = json_out(capsys, "exec", "--json")
    assert code == 1
    assert payload["error"]["code"] == "invalid_arguments"


# ---- '--' boundary ----------------------------------------------------------


def test_arguments_after_separator_pass_verbatim(capsys, config: Path) -> None:
    code, payload = json_out(capsys, "exec", "--json", "--", "/bin/echo", "-n", "-e", "a;b")
    assert code == 0
    assert payload["stdout"] == "-e a;b"


def test_text_mode_passes_target_output_through(capsys, config: Path) -> None:
    code, out, err = cli(capsys, "exec", "--", "echo", "hello")
    assert code == 0
    assert out == "hello\n"
    assert err == ""


# ---- host and command lifecycle ---------------------------------------------


def test_init_host_and_command_lifecycle(capsys, config: Path) -> None:
    code, payload = json_out(capsys, "init", "--json")
    assert code == 0 and payload["created"] is True
    code, payload = json_out(capsys, "init", "--json")
    assert code == 0 and payload["created"] is False

    code, payload = json_out(capsys, "host", "add", "main", "--ssh", "user@192.168.1.10", "--json")
    assert code == 0
    assert payload["host"] == {
        "name": "main",
        "transport": "ssh",
        "ssh_destination": "user@192.168.1.10",
    }

    code, payload = json_out(capsys, "host", "add", "main", "--ssh", "user@10.9.9.9", "--json")
    assert code == 1
    assert payload["error"]["code"] == "host_already_exists"

    code, payload = json_out(capsys, "host", "show", "main", "--json")
    assert code == 0 and payload["host"]["name"] == "main"

    code, payload = json_out(capsys, "host", "list", "--json")
    assert code == 0 and [h["name"] for h in payload["hosts"]] == ["main"]

    code, payload = json_out(
        capsys, "command", "add", "meishi", "--host", "main", "--bin", "meishi", "--json"
    )
    assert code == 0
    assert payload["command"] == {"name": "meishi", "host": "main", "bin": "meishi", "cwd": None}

    code, payload = json_out(capsys, "host", "remove", "main", "--json")
    assert code == 1
    assert payload["error"]["code"] == "host_in_use"
    assert payload["error"]["details"]["referenced_by"] == ["meishi"]

    code, payload = json_out(capsys, "command", "remove", "meishi", "--json")
    assert code == 0
    code, payload = json_out(capsys, "host", "remove", "main", "--json")
    assert code == 0 and payload["removed"] == "main"

    code, payload = json_out(capsys, "host", "remove", "main", "--json")
    assert code == 1 and payload["error"]["code"] == "host_not_found"


def test_command_run_uses_registered_host(capsys, config: Path) -> None:
    cli(capsys, "command", "add", "sh", "--host", "local", "--bin", "/bin/sh", "--json")
    # Arguments after '--' go to the registered bin, including option-like ones.
    code, payload = json_out(
        capsys, "command", "run", "sh", "--json", "--", "-c", "printf from-run"
    )
    assert code == 0
    assert payload["stdout"] == "from-run"
    assert payload["host"] == "local"


def test_command_run_unknown_command(capsys, config: Path) -> None:
    code, payload = json_out(capsys, "command", "run", "ghost", "--json")
    assert code == 1
    assert payload["error"]["code"] == "command_not_found"


def test_errors_go_to_stderr_in_text_mode(capsys, config: Path) -> None:
    code, out, err = cli(capsys, "host", "show", "ghost")
    assert code == 1
    assert out == ""
    assert "error[host_not_found]" in err
    assert "next:" in err


def test_timeout_option_is_honoured(capsys, config: Path) -> None:
    code, payload = json_out(
        capsys, "exec", "--json", "--timeout", "0.4", "--", "/bin/sh", "-c", "sleep 5"
    )
    assert code == 2
    assert payload["error"]["code"] == "timeout"


def test_invalid_duration_is_structured_error(capsys, config: Path) -> None:
    code, payload = json_out(capsys, "exec", "--json", "--timeout", "abc", "--", "true")
    assert code == 1
    assert payload["error"]["code"] == "invalid_duration"
