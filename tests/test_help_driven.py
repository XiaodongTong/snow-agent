"""Acceptance tests for the help-driven operation path (proposal §8).

Simulates an agent with no Snow-specific skill installed: it reads only the
CLI help — root, group and leaf levels — and derives every command line it
runs from command names, options and examples that the help text itself
shows. Nothing from ``snow_agent.core`` is imported and no internal
capability table is consulted; if an example disappears from the help, the
flow breaks, which is exactly the contract (``docs/cli-command-architecture.md``
§3: examples are constrained by tests so they never go stale).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from snow_agent.cli.app import run_cli


def help_text(capsys, *args: str) -> str:
    code = run_cli(list(args))
    assert code == 0, f"help for {args} failed"
    return capsys.readouterr().out


def shown_commands(text: str) -> list[str]:
    """Executable-looking command lines the help text itself shows.

    The title line (contains an em-dash) and the USAGE line (bracketed
    placeholders) are not examples and are excluded; comments are stripped.
    """
    lines = []
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped.startswith("snow-agent "):
            continue
        if "—" in stripped or "[" in stripped:
            continue
        lines.append(stripped.split("#")[0].strip())
    return lines


def derive_example(text: str, prefix: str) -> list[str]:
    """Return the argument list of the first shown example starting with prefix."""
    example = next(
        (line for line in shown_commands(text) if line.startswith(prefix)), None
    )
    assert example is not None, f"help shows no example starting with {prefix!r}"
    return example.split()[1:]  # drop the 'snow-agent' program name


def run_json(capsys, *args: str) -> tuple[int, dict]:
    code = run_cli(list(args))
    captured = capsys.readouterr()
    return code, json.loads(captured.out)


def test_agent_registers_tests_and_executes_from_help_alone(
    tmp_path: Path,
    snow_config: Path,
    pyfake_bin: Path,
    capsys,
) -> None:
    # The agent starts from the root help and finds the quick path.
    root = help_text(capsys, "--help")
    assert "host add" in root
    assert "host test" in root
    assert "exec" in root

    # Step 1: register the target, taking NAME and --ssh from the example.
    add_args = derive_example(root, "snow-agent host add")
    assert add_args[:2] == ["host", "add"]
    name = add_args[2]
    destination_flag = add_args[3]
    assert destination_flag == "--ssh"
    code, payload = run_json(capsys, *add_args[:4], "fake-target", "--json")
    assert code == 0
    assert payload["ok"] is True
    assert payload["host"]["name"] == name
    assert payload["host"]["ssh_destination"] == "fake-target"

    # Step 2: discover 'host test' through the group help, then run it.
    host_group = help_text(capsys, "host", "--help")
    assert "test" in host_group
    code, report = run_json(capsys, "host", "test", name, "--json")
    assert code == 0
    assert report["status"] == "pass"
    assert all(check["result"] == "pass" for check in report["checks"])

    # Step 3: run a one-shot command on it, discovering exec in the help.
    exec_help = help_text(capsys, "exec", "--help")
    exec_args = derive_example(exec_help, "snow-agent exec --host")
    assert exec_args[0] == "exec"
    assert exec_args[1] == "--host"
    separator = exec_args.index("--")
    # The help's OUTPUT section documents --json; the agent switches it on and
    # replaces the placeholder business argv with the real target command.
    assert "--json" in exec_help
    code, payload = run_json(
        capsys, *exec_args[:separator], "--json", "--", "true"
    )
    assert code == 0
    assert (payload["status"], payload["execution"], payload["exit_code"]) == (
        "completed",
        "finished",
        0,
    )
    assert payload["host"] == name


def test_agent_registers_and_reuses_a_command_from_help_alone(
    tmp_path: Path,
    snow_config: Path,
    pyfake_bin: Path,
    capsys,
) -> None:
    import conftest

    dump = conftest.make_argvdump(tmp_path)

    root = help_text(capsys, "--help")
    # The quick path names the reuse chain; the agent drills into it.
    assert "command add -> command check -> command run" in root

    command_group = help_text(capsys, "command", "--help")
    assert "add" in command_group and "check" in command_group
    assert "run" in command_group

    # The host must exist first: the agent registers it as the quick path says.
    root_add = derive_example(root, "snow-agent host add")
    assert root_add[:2] == ["host", "add"]
    code, _ = run_json(capsys, *root_add[:4], "fake-target", "--json")
    assert code == 0

    # Step 1: command add, values substituted into the shown example.
    add_help = help_text(capsys, "command", "add", "--help")
    add_args = derive_example(add_help, "snow-agent command add")
    assert add_args[:2] == ["command", "add"]
    assert "--host" in add_args and "--bin" in add_args
    code, payload = run_json(
        capsys,
        "command",
        "add",
        "probe",
        "--host",
        "main",
        "--bin",
        str(dump),
        "--json",
    )
    assert code == 0
    assert payload["ok"] is True
    assert payload["command"]["host"] == "main"

    # Step 2: command check resolves the executable without running it.
    check_help = help_text(capsys, "command", "check", "--help")
    check_args = derive_example(check_help, "snow-agent command check")
    assert check_args[:2] == ["command", "check"]
    code, report = run_json(capsys, "command", "check", "probe", "--json")
    assert code == 0
    assert report["result"] == "pass"
    assert report["resolved_path"] == str(dump)
    assert not (tmp_path / "argv-dump.bin").exists()  # check never starts it

    # Step 3: command run passes argv after '--' verbatim to the bin.
    run_help = help_text(capsys, "command", "run", "--help")
    run_args = derive_example(run_help, "snow-agent command run")
    assert run_args[:2] == ["command", "run"]
    assert "--" in run_args  # the example shows the argv separator
    code, payload = run_json(
        capsys,
        "command",
        "run",
        "probe",
        "--json",
        "--",
        "help-driven",
        "a b",
    )
    assert code == 0
    assert (payload["status"], payload["exit_code"]) == ("completed", 0)
    assert conftest.read_arg_dump(tmp_path) == [b"help-driven", b"a b"]

    # Recovery: a wrong --bin fails command check with the documented error.
    run_json(
        capsys,
        "command",
        "add",
        "ghost",
        "--host",
        "main",
        "--bin",
        "no-such-bin-xyz",
        "--json",
    )
    code, report = run_json(capsys, "command", "check", "ghost", "--json")
    assert code == 1
    assert report["result"] == "fail"
    assert report["error"]["code"] == "remote_executable_not_found"


def test_help_is_offline_needs_no_daemon_and_no_config(
    tmp_path: Path,
    snow_config: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))  # no ssh or other tools available

    for path in (
        ("--help",),
        ("host", "--help"),
        ("host", "add", "--help"),
        ("exec", "--help"),
        ("command", "run", "--help"),
    ):
        assert run_cli(list(path)) == 0
    capsys.readouterr()  # discard the text helps collected above

    code, payload = run_json(capsys, "help", "exec", "--format", "json")
    assert code == 0
    assert payload["kind"] == "capability"
    assert payload["usage"].startswith("snow-agent exec")
    assert payload["examples"]

    # Reading help never touched the configuration or started anything.
    assert not snow_config.exists()
