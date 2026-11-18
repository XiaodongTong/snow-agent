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
import os
import shutil
import subprocess
import sys
import time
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
        ("init", "--help"),
        ("skill", "--help"),
        ("upgrade", "--help"),
        ("host", "--help"),
        ("host", "add", "--help"),
        ("exec", "--help"),
        ("command", "run", "--help"),
        ("delegate", "--help"),
        ("delegate", "submit", "--help"),
        ("delegate", "targets", "--help"),
        ("task", "--help"),
        ("task", "list", "--help"),
        ("task", "show", "--help"),
        ("task", "cancel", "--help"),
        ("task", "resume", "--help"),
        ("task", "report", "--help"),
        ("daemon", "--help"),
        ("daemon", "start", "--help"),
        ("daemon", "stop", "--help"),
        ("daemon", "status", "--help"),
        ("_rpc", "--help"),
    ):
        assert run_cli(list(path)) == 0
    capsys.readouterr()  # discard the text helps collected above

    # The text help and the machine-readable contract come from one source for
    # every delivered command group.
    for path in (
        ("delegate", "submit"),
        ("delegate", "targets"),
        ("task", "show"),
        ("daemon", "status"),
    ):
        code, payload = run_json(capsys, "help", *path, "--format", "json")
        assert code == 0
        assert payload["kind"] == "capability"
        assert payload["usage"].startswith("snow-agent " + " ".join(path))
        assert payload["examples"]

    code, payload = run_json(capsys, "help", "exec", "--format", "json")
    assert code == 0
    assert payload["kind"] == "capability"
    assert payload["usage"].startswith("snow-agent exec")
    assert payload["examples"]

    # Reading help never touched the configuration or started anything.
    assert not snow_config.exists()


# ---- delegation quick path (daemon start -> delegate submit -> task show) ------


def git(*args: str, cwd: Path) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True
    )
    return proc.stdout.strip()


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    git("init", "-q", "-b", "main", cwd=path)
    git("config", "user.email", "test@snow.invalid", cwd=path)
    git("config", "user.name", "Snow Test", cwd=path)
    (path / "README.md").write_text("# help-driven repo\n", encoding="utf-8")
    git("add", "-A", cwd=path)
    git("commit", "-q", "-m", "init", cwd=path)
    return path.resolve()


@pytest.fixture
def delegation_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> Path:
    """Isolated config dir on a short path.

    The per-task unix socket lives inside this directory, so pytest's deep
    tmp tree would exceed the OS length limit; /tmp stays short. Teardown
    stops the daemon so a failing assertion never leaks a scheduler process.
    """
    config_dir = Path(
        f"/tmp/snow-agent-help-{os.getpid()}-{int(time.monotonic() * 1000) % 1000000}"
    )
    config_dir.mkdir(parents=True)
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(config_dir))
    yield config_dir
    run_cli(["daemon", "stop"])
    capsys.readouterr()
    shutil.rmtree(config_dir, ignore_errors=True)


def test_agent_delegates_a_project_from_help_alone(
    tmp_path: Path,
    delegation_config: Path,
    fake_codex_bin: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    repo = make_repo(tmp_path / "repo")
    plans = tmp_path / "plans"
    plans.mkdir()
    plan = plans / "B.md"
    plan.write_text("Add src/feature.py with VALUE = 1.\n", encoding="utf-8")

    # The fake codex (conftest) doubles the native agent for this project.
    fake_cfg = tmp_path / "fake-codex-config.json"
    fake_cfg.write_text(
        json.dumps(
            {
                "projects": {
                    str(repo): {
                        "implement": {
                            "files": [
                                {
                                    "repo": str(repo),
                                    "path": "src/feature.py",
                                    "content": "VALUE = 1\n",
                                }
                            ],
                            "changes": [{"repo": str(repo), "paths": ["src/feature.py"]}],
                            "validation": [
                                {
                                    "repo": str(repo),
                                    "argv": [sys.executable, "-c", "print('validation ok')"],
                                }
                            ],
                            "adjustments": "checked against latest source; no adjustments",
                        },
                        "implement_steps": ["report"],
                        "commit_steps": ["report"],
                    }
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("SNOW_FAKE_CODEX_CONFIG", str(fake_cfg))

    # Layered discovery: root -> delegate group -> leaf examples.
    root = help_text(capsys, "--help")
    assert "delegate" in root and "task" in root and "daemon" in root
    delegate_group = help_text(capsys, "delegate", "--help")
    assert "submit" in delegate_group and "targets" in delegate_group

    # The submit example fixes the option order; the agent substitutes the
    # placeholder values (--cwd PATH, --file FILE) with its own project.
    submit_help = help_text(capsys, "delegate", "submit", "--help")
    assert "daemon_not_running" in submit_help  # the documented first failure
    submit_args = derive_example(submit_help, "snow-agent delegate submit")
    assert submit_args[:2] == ["delegate", "submit"]
    assert submit_args[2::2] == ["--cwd", "--agent", "--file"]

    # With no daemon the documented error names the recovery step.
    code, payload = run_json(
        capsys,
        *submit_args[:2],
        "--cwd",
        str(repo),
        "--agent",
        "codex",
        "--file",
        str(plan),
        "--json",
    )
    assert code == 1
    assert payload["error"]["code"] == "daemon_not_running"
    assert any("daemon start" in step for step in payload["error"]["next_steps"])

    # Recovery through the daemon group help, then availability check.
    daemon_group = help_text(capsys, "daemon", "--help")
    assert "start" in daemon_group and "status" in daemon_group
    start_help = help_text(capsys, "daemon", "start", "--help")
    start_args = derive_example(start_help, "snow-agent daemon start")
    code, payload = run_json(capsys, *start_args, "--json")
    assert code == 0
    assert payload["started"] is True

    targets_help = help_text(capsys, "delegate", "targets", "--help")
    targets_args = derive_example(targets_help, "snow-agent delegate targets")
    code, payload = run_json(capsys, *targets_args, "--json")
    assert code == 0
    codex = next(t for t in payload["targets"] if t["agent"] == "codex")
    assert codex["available"] is True

    # Submit for real: a task id comes back while the work is still queued.
    code, payload = run_json(
        capsys,
        *submit_args[:2],
        "--cwd",
        str(repo),
        "--agent",
        "codex",
        "--file",
        str(plan),
        "--json",
    )
    assert code == 0
    task_id = payload["task_id"]
    assert payload["state"] == "queued"
    assert payload["project"] == str(repo)

    # Progress and the final conclusion come from task show alone.
    show_help = help_text(capsys, "task", "show", "--help")
    show_args = derive_example(show_help, "snow-agent task show")
    assert show_args[:2] == ["task", "show"]

    task: dict = {}
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        code, payload = run_json(capsys, *show_args[:2], task_id, "--json")
        assert code == 0
        task = payload["task"]
        if task["state"] in ("completed", "blocked", "unknown", "cancelled"):
            break
        time.sleep(0.5)
    assert task["state"] == "completed", task
    assert task["commits"] and task["commits"][0]["repo"] == str(repo)
    assert (repo / "src" / "feature.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    assert git("status", "--porcelain", cwd=repo) == ""  # committed, not left dirty

    # Stop scheduling once the queue is empty (example from daemon stop help).
    stop_help = help_text(capsys, "daemon", "stop", "--help")
    stop_args = derive_example(stop_help, "snow-agent daemon stop")
    code, payload = run_json(capsys, *stop_args, "--json")
    assert code == 0
    assert payload["was_running"] is True
