"""Baseline tests for the CLI layer: help, JSON structure and exit codes."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from snow_agent import __version__
from snow_agent.cli.app import run_cli
from snow_agent.core.help import capability_json, render_text
from snow_agent.core.shell_init import EXIT_CWD_FILE_ENV, handoff_exit_cwd
from snow_agent.entrypoints import cli as entrypoints_cli
from snow_agent.entrypoints.cli import main


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(tmp_path / "config"))
    return tmp_path / "config"


def cli(capsys, *args: str) -> tuple[int, str, str]:
    code = run_cli(list(args))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def json_out(capsys, *args: str) -> tuple[int, dict]:
    code, out, _ = cli(capsys, *args)
    return code, json.loads(out)


# ---- help ------------------------------------------------------------------


def test_no_arguments_non_interactive_shows_root_help(
    capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False, raising=False)
    code = main([])
    out = capsys.readouterr().out
    assert code == 0
    assert "QUICK PATH" in out
    assert "host pair" in out


def test_no_arguments_interactive_launches_tty_tui(
    capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    recorded: list[list[str]] = []

    def fake_launch(argv: list[str]) -> int:
        recorded.append(list(argv))
        return 42

    monkeypatch.setattr(entrypoints_cli.tui, "launch", fake_launch)
    try:
        assert main([]) == 42
    finally:
        capsys.readouterr()
    assert recorded == [[]]


def test_root_help_and_layered_help(capsys) -> None:
    code, out, _ = cli(capsys, "--help")
    assert code == 0
    assert "SUBCOMMANDS" in out
    code, out, _ = cli(capsys, "host", "--help")
    assert code == 0
    assert "pair" in out and "remove" in out and "paired" in out and "unpair" in out
    code, out, _ = cli(capsys, "host", "pair", "--help")
    assert code == 0
    assert "ADDRESS NAME" in out or "ADDRESS" in out
    assert "EXAMPLES" in out and "OUTPUT" in out and "ERRORS" in out


def test_help_tree_mentions_no_ssh_usage(capsys) -> None:
    """The command tree and layered help no longer teach the SSH transport."""
    code, out, _ = cli(capsys, "--help")
    assert code == 0
    assert "ssh" not in out.lower().replace("re-pair", "")
    for path in (
        ("host", "pair"),
        ("host", "list"),
        ("host", "paired"),
        ("daemon", "start"),
        ("exec",),
        ("command", "add"),
        ("delegate", "submit"),
        ("task", "list"),
    ):
        text = render_text(path)
        assert "--ssh" not in text, path
        assert "ssh destination" not in text.lower(), path


def test_help_command_is_offline_json(capsys) -> None:
    code, payload = json_out(capsys, "help", "command", "add", "--format", "json")
    assert code == 0
    assert payload["kind"] == "capability"
    assert payload["path"] == ["command", "add"]
    assert payload["usage"] == (
        "snow-agent command add NAME [--host local] --bin EXECUTABLE"
    )
    assert any(opt["flag"] == "--bin" and opt["required"] for opt in payload["options"])
    assert payload["examples"]


def test_planned_command_returns_structured_error(capsys) -> None:
    code, payload = json_out(capsys, "mcp", "--json")
    assert code == 1
    assert payload["ok"] is False
    assert payload["error"]["code"] == "not_available"


def test_ops_commands_delivered(capsys) -> None:
    """config/doctor left the planned set; their help is offline-readable."""
    code, payload = json_out(capsys, "--help", "--json")
    assert code == 0
    planned = payload["planned_commands"]
    assert "config" not in planned
    assert "doctor" not in planned
    for command in ("config", "doctor"):
        code, payload = json_out(capsys, "help", command, "--format", "json")
        assert code == 0
        assert payload["path"] == [command]


def test_unknown_command_returns_structured_error(capsys) -> None:
    code, payload = json_out(capsys, "no-such-thing", "--json")
    assert code == 1
    assert payload["error"]["code"] == "unknown_command"


def test_unknown_format_value_is_structured_error(capsys) -> None:
    code, payload = json_out(capsys, "help", "host", "--format", "xml", "--json")
    assert code == 1
    assert payload["ok"] is False
    assert payload["error"]["code"] == "invalid_option_value"
    assert "text" in payload["error"]["message"] and "json" in payload["error"]["message"]


def test_help_short_alias_is_accepted(capsys) -> None:
    code, out, _ = cli(capsys, "host", "pair", "-h")
    assert code == 0
    assert "ADDRESS" in out


def test_help_alias_is_declared_in_capability_object() -> None:
    payload = capability_json(("exec",))
    help_opt = next(opt for opt in payload["options"] if opt["flag"] == "--help")
    assert help_opt["alias"] == "-h"
    text = render_text(("exec",))
    assert "--help, -h" in text


def test_delegate_submit_help_documents_both_workflows(capsys) -> None:
    code, out, _ = cli(capsys, "delegate", "submit", "--help")
    assert code == 0
    assert "--workflow" in out
    assert "coding|free" in out
    assert "coding" in out
    assert "free" in out
    assert "no git commit" in out
    assert "must use coding" in out
    assert "test report or research" in out


def test_exec_help_documents_encoding_and_truncation_fields() -> None:
    text = render_text(("exec",))
    assert "stdout_encoding" in text
    assert "stderr_encoding" in text
    assert "stdout_truncated" in text
    assert "stderr_truncated" in text
    text = render_text(("command", "run"))
    assert "stdout_truncated" in text and "stderr_truncated" in text


@pytest.mark.parametrize(
    "path",
    [("exec",), ("command", "run")],
)
def test_json_field_enumeration_covers_result_contract(path) -> None:
    text = render_text(path)
    for field in (
        "schema_version",
        "host",
        "status",
        "execution",
        "exit_code",
        "transport_exit_code",
        "stdout",
        "stderr",
        "output_complete",
        "duration_ms",
        "error",
    ):
        assert field in text, (path, field)


@pytest.mark.parametrize(
    "path",
    [("exec",), ("command", "run"), ("command", "check")],
)
def test_cwd_not_found_is_declared_where_it_can_occur(path) -> None:
    """Local --cwd failures surface as cwd_not_found; help must list it."""
    text = render_text(path)
    assert "cwd_not_found" in text, path
    payload = capability_json(path)
    assert "cwd_not_found" in {entry["code"] for entry in payload["errors"]}, path


def test_cwd_not_found_is_not_declared_where_it_cannot_occur() -> None:
    """host paired reads no working directories, so it must not claim the code."""
    payload = capability_json(("host", "paired"))
    assert "cwd_not_found" not in {entry["code"] for entry in payload["errors"]}


def test_root_unknown_option_help_hint_has_no_doubled_program_name(capsys) -> None:
    code, _, err = cli(capsys, "--nope")
    assert code == 1
    assert "Unknown option '--nope'" in err
    assert "Run 'snow-agent --help'" in err
    assert "snow-agent snow-agent" not in err


# ---- version ----------------------------------------------------------------


def test_root_version_text(capsys) -> None:
    code, out, _ = cli(capsys, "--version")
    assert code == 0
    assert out == f"snow-agent {__version__}\n"


def test_root_version_json(capsys) -> None:
    code, payload = json_out(capsys, "--version", "--json")
    assert code == 0
    assert payload == {"schema_version": 1, "kind": "version", "version": __version__}


def test_version_is_declared_in_root_capability_and_help() -> None:
    payload = capability_json(())
    assert any(opt["flag"] == "--version" for opt in payload["options"])
    assert "--version" in render_text(())


# ---- shell-init ---------------------------------------------------------------


def test_shell_init_prints_the_wrapper_and_lists_itself(capsys) -> None:
    code, out, _ = cli(capsys, "shell-init")
    assert code == 0
    assert f"{EXIT_CWD_FILE_ENV}=" in out
    assert "snow() {" in out and "snow-agent() {" in out
    code, payload = json_out(capsys, "shell-init", "--json")
    assert code == 0
    assert payload == {"schema_version": 1, "ok": True, "script": out}
    code, out, _ = cli(capsys, "--help")
    assert any(line.startswith("  shell-init") for line in out.splitlines())


def test_handoff_exit_cwd_reports_only_a_moved_chat(tmp_path, monkeypatch) -> None:
    started, final = tmp_path / "started", tmp_path / "final dir"
    report = tmp_path / "report"
    report.touch()
    monkeypatch.delenv(EXIT_CWD_FILE_ENV, raising=False)
    handoff_exit_cwd(started, final)
    assert report.read_text() == ""

    monkeypatch.setenv(EXIT_CWD_FILE_ENV, str(report))
    handoff_exit_cwd(started, started)
    assert report.read_text() == ""

    handoff_exit_cwd(started, final)
    assert report.read_text() == f"{final}\n"

    monkeypatch.setenv(EXIT_CWD_FILE_ENV, str(tmp_path / "absent"))
    handoff_exit_cwd(started, final)
    assert not (tmp_path / "absent").exists()


@pytest.mark.parametrize("shell", ["zsh", "bash"])
def test_shell_init_wrapper_follows_the_chat_workspace(
    tmp_path, capsys, shell: str
) -> None:
    """The snippet keeps the exit status and moves only on a reported workspace."""
    if shutil.which(shell) is None:
        pytest.skip(f"{shell} is not installed")
    code, script, _ = cli(capsys, "shell-init")
    assert code == 0
    start, target, tmp = tmp_path / "start dir", tmp_path / "target dir", tmp_path / "tmp"
    start.mkdir()
    target.mkdir()
    tmp.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("snow", "snow-agent"):
        fake = bin_dir / name
        fake.write_text(
            '#!/bin/sh\n'
            'case "$1" in\n'
            '  moved) printf "%s\\n" "$TARGET" > "$SNOW_AGENT_EXIT_CWD_FILE" ;;\n'
            '  gone) printf "%s\\n" "$PWD/deleted" > "$SNOW_AGENT_EXIT_CWD_FILE" ;;\n'
            'esac\n'
            'exit 5\n',
            encoding="utf-8",
        )
        fake.chmod(0o755)
    zdotdir = tmp_path / "zdotdir"
    zdotdir.mkdir()
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "TMPDIR": str(tmp),
        "ZDOTDIR": str(zdotdir),
        "SCRIPT": script,
        "TARGET": str(target),
    }

    def run(name: str, argument: str) -> str:
        scenario = (
            'eval "$SCRIPT"\n'
            f'{name} "$ARG"\n'
            'code=$?\n'
            'printf "%s|%s|%s\\n" "$code" "$PWD" "${SNOW_AGENT_EXIT_CWD_FILE-unset}"\n'
        )
        proc = subprocess.run(
            [shell, "-c", scenario],
            cwd=start,
            env={**env, "ARG": argument},
            capture_output=True,
            text=True,
            check=True,
        )
        assert proc.stderr == ""
        return proc.stdout

    assert run("snow", "moved") == f"5|{target}|unset\n"
    assert run("snow-agent", "gone") == f"5|{start}|unset\n"
    assert run("snow-agent", "keep") == f"5|{start}|unset\n"
    assert list(tmp.iterdir()) == []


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
    code, payload = json_out(capsys, "exec", "--json", "--", "no-such-binary-snow")
    assert code == 1
    assert payload["error"]["code"] == "executable_not_found"


def test_timeout_exits_two(capsys, config: Path) -> None:
    code, payload = json_out(
        capsys, "exec", "--json", "--timeout", "0.4", "--", "/bin/sh", "-c", "sleep 5"
    )
    assert code == 2
    assert payload["error"]["code"] == "timeout"


def test_missing_target_argv_is_usage_error(capsys, config: Path) -> None:
    code, payload = json_out(capsys, "exec", "--json")
    assert code == 1
    assert payload["error"]["code"] == "invalid_arguments"


# ---- '--' boundary ----------------------------------------------------------


def test_arguments_after_separator_pass_verbatim(capsys, config: Path) -> None:
    # printf reprints every argument. /bin/echo -e is a GNU flag, so it cannot
    # witness that "-e" survived the '--' boundary on Linux.
    code, payload = json_out(
        capsys,
        "exec",
        "--json",
        "--",
        "/usr/bin/printf",
        "%s\n",
        "-n",
        "-e",
        "a;b",
    )
    assert code == 0
    assert payload["stdout"] == "-n\n-e\na;b\n"


def test_text_mode_passes_target_output_through(capsys, config: Path) -> None:
    code, out, err = cli(capsys, "exec", "--", "echo", "hello")
    assert code == 0
    assert out == "hello\n"
    assert err == ""


# ---- host and command lifecycle ---------------------------------------------


def _write_legacy_ssh_config(config: Path) -> None:
    """A schema-1 document with an SSH host and a command referencing it."""
    config.mkdir(parents=True, exist_ok=True)
    (config / "config.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "hosts": [
                    {
                        "name": "legacy",
                        "transport": "ssh",
                        "ssh_destination": "user@192.168.1.99",
                    }
                ],
                "commands": [
                    {"name": "meishi", "host": "legacy", "bin": "meishi", "cwd": None}
                ],
            }
        ),
        encoding="utf-8",
    )


def test_init_host_and_command_lifecycle(capsys, config: Path) -> None:
    code, payload = json_out(capsys, "init", "--json")
    assert code == 0 and payload["created"] is True
    code, payload = json_out(capsys, "init", "--json")
    assert code == 0 and payload["created"] is False

    from snow_agent.core.config import ConfigStore

    ConfigStore().pair_host(
        "main", "http://192.168.1.10:8801", "tok-1", paired_ip="192.168.1.5"
    )

    code, payload = json_out(capsys, "host", "show", "main", "--json")
    assert code == 0
    assert payload["host"] == {
        "name": "main",
        "transport": "http",
        "address": "http://192.168.1.10:8801",
    }
    assert "token" not in payload["host"]

    code, payload = json_out(capsys, "host", "list", "--json")
    assert code == 0 and [h["name"] for h in payload["hosts"]] == ["main"]

    # Re-pairing the same name replaces the record instead of erroring.
    ConfigStore().pair_host("main", "http://192.168.1.10:8802", "tok-2")
    code, payload = json_out(capsys, "host", "show", "main", "--json")
    assert payload["host"]["address"] == "http://192.168.1.10:8802"

    code, payload = json_out(
        capsys, "command", "add", "sh", "--host", "local", "--bin", "/bin/sh", "--json"
    )
    assert code == 0
    assert payload["command"] == {"name": "sh", "host": "local", "bin": "/bin/sh", "cwd": None}

    code, payload = json_out(capsys, "host", "remove", "main", "--json")
    assert code == 0 and payload["removed"] == "main"

    code, payload = json_out(capsys, "host", "remove", "main", "--json")
    assert code == 1 and payload["error"]["code"] == "host_not_found"


def test_command_add_rejects_remote_host(capsys, config: Path) -> None:
    code, payload = json_out(
        capsys, "command", "add", "x", "--host", "main", "--bin", "x", "--json"
    )
    assert code == 1
    assert payload["error"]["code"] == "remote_exec_unsupported"


def test_legacy_ssh_records_guide_repair_instead_of_crashing(
    capsys, config: Path
) -> None:
    _write_legacy_ssh_config(config)

    code, payload = json_out(capsys, "host", "list", "--json")
    assert code == 0
    assert payload["hosts"] == [
        {
            "name": "legacy",
            "transport": "ssh",
            "ssh_destination": "user@192.168.1.99",
        }
    ]
    code, out, _ = cli(capsys, "host", "list")
    assert "re-pair required" in out

    code, payload = json_out(capsys, "host", "remove", "legacy", "--json")
    assert code == 1
    assert payload["error"]["code"] == "host_in_use"
    assert payload["error"]["details"]["referenced_by"] == ["meishi"]

    # Delegation through the legacy record gives the re-pair guidance.
    code, payload = json_out(capsys, "task", "list", "--host", "legacy", "--json")
    assert code == 1
    assert payload["error"]["code"] == "ssh_transport_removed"
    steps = " ".join(payload["error"]["next_steps"])
    assert "daemon start --port" in steps and "host pair" in steps

    # Running the legacy command points at the same repair path.
    code, payload = json_out(capsys, "command", "run", "meishi", "--json")
    assert code == 1
    assert payload["error"]["code"] == "ssh_transport_removed"

    code, payload = json_out(capsys, "command", "remove", "meishi", "--json")
    assert code == 0
    code, payload = json_out(capsys, "host", "remove", "legacy", "--json")
    assert code == 0 and payload["removed"] == "legacy"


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


def test_invalid_duration_is_structured_error(capsys, config: Path) -> None:
    code, payload = json_out(capsys, "exec", "--json", "--timeout", "abc", "--", "true")
    assert code == 1
    assert payload["error"]["code"] == "invalid_duration"


# ---- pairing CLI surface -------------------------------------------------------


def test_host_pair_rejects_invalid_address_before_network(capsys, config: Path) -> None:
    code, payload = json_out(
        capsys, "host", "pair", "ftp://192.168.1.10:8801", "main", "--json"
    )
    assert code == 1
    assert payload["error"]["code"] == "invalid_pairing_address"


def test_host_pair_rejects_invalid_name(capsys, config: Path) -> None:
    code, payload = json_out(
        capsys, "host", "pair", "http://127.0.0.1:8801", "bad!name", "--json"
    )
    assert code == 1
    assert payload["error"]["code"] == "invalid_host_name"


def test_host_pair_unreachable_is_structured(capsys, config: Path) -> None:
    # Port 1 on loopback is not listening in test environments; the failure
    # must be a structured, actionable error either way.
    code, payload = json_out(
        capsys, "host", "pair", "http://127.0.0.1:1", "main", "--timeout", "1s", "--json"
    )
    assert code == 1
    assert payload["error"]["code"] == "pairing_unreachable"
    assert payload["error"]["next_steps"]


def test_host_paired_and_unpair_lifecycle(capsys, config: Path) -> None:
    from snow_agent.core.pairing import PairingStore

    PairingStore().confirm("backup", "192.168.1.5")

    code, payload = json_out(capsys, "host", "paired", "--json")
    assert code == 0
    assert payload["pairings"] == [
        {"name": "backup", "ip": "192.168.1.5", "paired_at": payload["pairings"][0]["paired_at"]}
    ]
    code, out, _ = cli(capsys, "host", "paired")
    assert "backup" in out and "192.168.1.5" in out

    code, payload = json_out(capsys, "host", "unpair", "ghost", "--json")
    assert code == 1
    assert payload["error"]["code"] == "pairing_not_found"

    code, payload = json_out(capsys, "host", "unpair", "backup", "--json")
    assert code == 0 and payload["removed"] == "backup"

    code, payload = json_out(capsys, "host", "paired", "--json")
    assert code == 0 and payload["pairings"] == []


# ---- delegate models / model selection -------------------------------------


def test_delegate_models_json_envelope(capsys, config: Path, monkeypatch) -> None:
    from snow_agent.core import services

    captured: dict = {}

    def fake_delegate_models(agent: str, *, host: str = "local") -> dict:
        captured.update(agent=agent, host=host)
        return {
            "agent": agent,
            "source": "cli-catalog",
            "source_command": "codex debug models",
            "provider_mode": "optional",
            "fast_supported": True,
            "providers": [
                {
                    "provider": None,
                    "models": [
                        {
                            "model": "gpt-6.1-sol",
                            "reasoning": ["low", "medium", "high"],
                            "default_reasoning": "medium",
                            "fast": True,
                        }
                    ],
                }
            ],
            "default": {"provider": None, "model": "gpt-6.1-sol", "reasoning": "high"},
            "notes": "",
        }

    monkeypatch.setattr(services, "delegate_models", fake_delegate_models)
    code, payload = json_out(capsys, "delegate", "models", "--agent", "codex", "--json")
    assert code == 0
    assert captured == {"agent": "codex", "host": "local"}
    assert payload["ok"] is True
    catalog = payload["catalog"]
    assert catalog["fast_supported"] is True
    assert catalog["providers"][0]["models"][0]["model"] == "gpt-6.1-sol"


def test_delegate_models_text_mode_lists_reasoning_and_fast(
    capsys, config: Path, monkeypatch
) -> None:
    from snow_agent.core import services

    monkeypatch.setattr(
        services,
        "delegate_models",
        lambda agent, host="local": {
            "agent": agent,
            "source": "cli-catalog",
            "source_command": "agent models",
            "provider_mode": "none",
            "fast_supported": True,
            "providers": [
                {
                    "provider": None,
                    "models": [
                        {"model": "grok-4.7-low", "reasoning": ["low"], "fast": False},
                        {"model": "grok-4.7-low-fast", "reasoning": ["low"], "fast": True},
                    ],
                }
            ],
            "default": None,
            "notes": "note text",
        },
    )
    code, out, _ = cli(capsys, "delegate", "models", "--agent", "cursor")
    assert code == 0
    assert "grok-4.7-low-fast" in out
    assert "reasoning: low" in out
    assert "[fast]" in out
    assert "default: the agent's own current selection" in out
    assert "note text" in out


def test_delegate_submit_forwards_selection_options(
    capsys, config: Path, monkeypatch
) -> None:
    from snow_agent.core import services

    captured: dict = {}

    def fake_submit_delegation(**kwargs):
        captured.update(kwargs)
        return {
            "task_id": "t-test",
            "state": "queued",
            "queue_position": 0,
            "project": "/repo",
            "title": "Run the plan",
            "model_selection_request": {
                "provider": "zai",
                "model": "glm-5.3",
                "reasoning": "high",
                "fast": True,
            },
        }

    monkeypatch.setattr(services, "submit_delegation", fake_submit_delegation)
    code, out, _ = cli(
        capsys,
        "delegate", "submit",
        "--cwd", "/repo", "--agent", "codex", "--title", "Run the plan", "--task", "plan",
        "--provider", "zai", "--model", "glm-5.3", "--reasoning", "high", "--fast",
    )
    assert code == 0
    assert captured["provider"] == "zai"
    assert captured["model"] == "glm-5.3"
    assert captured["reasoning"] == "high"
    assert captured["fast"] is True
    assert captured["title"] == "Run the plan"
    assert "title: Run the plan" in out
    assert "model: zai / glm-5.3 / reasoning=high / fast" in out


def test_delegate_submit_without_selection_omits_the_line(
    capsys, config: Path, monkeypatch
) -> None:
    from snow_agent.core import services

    captured: dict = {}

    def fake_submit_delegation(**kwargs):
        captured.update(kwargs)
        return {"task_id": "t-test", "state": "queued", "queue_position": 0,
                "project": "/repo"}

    monkeypatch.setattr(services, "submit_delegation", fake_submit_delegation)
    code, out, _ = cli(
        capsys,
        "delegate", "submit",
        "--cwd", "/repo", "--agent", "codex", "--title", "Run the plan", "--task", "plan",
    )
    assert code == 0
    assert captured["provider"] is None
    assert captured["model"] is None
    assert captured["reasoning"] is None
    assert captured["fast"] is False
    assert "model:" not in out


def test_delegate_models_help_documents_selection_contract(capsys) -> None:
    code, out, _ = cli(capsys, "help", "delegate", "models")
    assert code == 0
    assert "--agent AGENT" in out
    assert "thinking" in out or "reasoning" in out
    assert "Start Plan" in out and "Coding Plan" in out
    code, payload = json_out(capsys, "help", "delegate", "submit", "--format", "json")
    assert code == 0
    flags = {opt["flag"] for opt in payload["options"]}
    assert {"--provider", "--model", "--reasoning", "--fast"} <= flags


def test_delegate_models_text_and_json_render_zcode_plans(
    capsys, config: Path, monkeypatch
) -> None:
    from snow_agent.core import services
    from snow_agent.core.model_catalog import parse_zcode_catalog

    confirmed_catalog = parse_zcode_catalog(
        {
            "family": "bigmodel",
            "account_status": "logged_in",
            "connection": {
                "kind": "individual-coding-plan",
                "connected": True,
                "status": "connected",
            },
            "desktop_default": None,
            "builtin": {
                "start_plan_models": ["GLM-5.3-Flash", "GLM-5.2", "GLM-5-Turbo"],
                "individual_coding_plan_models": ["GLM-5.3", "GLM-5.3-Flash"],
                "team_coding_plan_models": ["GLM-5.3", "GLM-5.3-Flash"],
                "template_models": ["GLM-5.3", "GLM-5.3-Flash"],
            },
            "start_plan": {"status": "available", "models": ["GLM-5.3-Flash"], "reason": None},
        }
    )
    monkeypatch.setattr(services, "delegate_models", lambda agent, host="local": confirmed_catalog)
    code, out, _ = cli(capsys, "delegate", "models", "--agent", "zcode")
    assert code == 0
    assert "Start Plan (account:bigmodel-start-plan)  [source: live-entitlement, status: available]:" in out
    assert "Coding Plan (Individual) (account:bigmodel-individual-coding-plan)  [source: builtin-catalog, status: connected]:" in out
    # When Start Plan only entitles Flash, other promo models do not appear in Start Plan text.
    start_section = out.split("Coding Plan (Individual)")[0]
    assert "GLM-5.3-Flash" in start_section
    assert "GLM-5.2" not in start_section
    assert "GLM-5-Turbo" not in start_section
    assert "default: Start Plan (account:bigmodel-start-plan) / GLM-5.3-Flash / reasoning=high [confirmed]" in out

    code, payload = json_out(capsys, "delegate", "models", "--agent", "zcode", "--json")
    assert code == 0
    assert payload["catalog"]["source"] == "account-plan"
    assert [g["plan"] for g in payload["catalog"]["providers"]] == [
        "start-plan",
        "individual-coding-plan",
    ]

    unknown_catalog = parse_zcode_catalog(
        {
            "family": "zai",
            "account_status": "logged_in",
            "connection": {
                "kind": "team-coding-plan",
                "connected": True,
                "status": "connected",
            },
            "desktop_default": {
                "provider_id": "account:zai-team-coding-plan",
                "model_id": "GLM-5.3",
                "reasoning": "high",
            },
            "builtin": {
                "start_plan_models": ["GLM-5.3-Flash", "GLM-5.2", "GLM-5-Turbo"],
                "individual_coding_plan_models": ["GLM-5.3", "GLM-5.3-Flash"],
                "team_coding_plan_models": ["GLM-5.3", "GLM-5.3-Flash"],
                "template_models": ["GLM-5.3", "GLM-5.3-Flash"],
            },
            "start_plan": {"status": "query_failed", "models": None, "reason": "balance_request_failed"},
        }
    )
    monkeypatch.setattr(services, "delegate_models", lambda agent, host="local": unknown_catalog)
    code, out, _ = cli(capsys, "delegate", "models", "--agent", "zcode")
    assert code == 0
    assert "status: query_failed" in out
    assert "candidates: GLM-5.3-Flash, GLM-5.2, GLM-5-Turbo" in out
    assert "Coding Plan (Team) (account:zai-team-coding-plan)" in out
    assert "default: Coding Plan (Team) (account:zai-team-coding-plan) / GLM-5.3-Flash / reasoning=high [confirmed]" in out


def test_delegate_submit_renders_partial_selection(capsys, config: Path, monkeypatch) -> None:
    from snow_agent.core import services

    monkeypatch.setattr(
        services,
        "submit_delegation",
        lambda **kwargs: {
            "task_id": "t-part",
            "state": "queued",
            "queue_position": 0,
            "project": "/repo",
            "model_selection_request": {"reasoning": "high"},
        },
    )
    code, out, _ = cli(
        capsys, "delegate", "submit", "--cwd", "/repo", "--agent", "codex",
        "--title", "Run the plan", "--task", "plan", "--reasoning", "high",
    )
    assert code == 0
    assert "model: reasoning=high" in out
