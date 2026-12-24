"""Acceptance tests for the help-driven operation path (proposal §8).

Simulates an agent with no Snow-specific skill installed: it reads only the
CLI help at the root, group and leaf levels and derives command lines from
the names, options and examples it shows. Delegation uses the real task
store with a controlled scheduler and adapter availability.
"""

from __future__ import annotations

import json
import subprocess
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


def test_agent_pairs_and_executes_from_help_alone(
    tmp_path: Path,
    snow_config: Path,
    capsys,
) -> None:
    # The agent starts from the root help and finds the quick path.
    root = help_text(capsys, "--help")
    assert "daemon start --port" in root
    assert "host pair" in root
    assert "exec" in root

    # Step 1: discover 'host pair' through the group help, then its example.
    host_group = help_text(capsys, "host", "--help")
    assert "pair" in host_group and "paired" in host_group and "unpair" in host_group
    pair_help = help_text(capsys, "host", "pair", "--help")
    pair_args = derive_example(pair_help, "snow-agent host pair")
    assert pair_args[:2] == ["host", "pair"]
    assert pair_args[2].startswith("http://")

    # Substituting an address where nothing listens yields the documented,
    # structured failure with recovery steps naming the daemon listener.
    code, payload = run_json(
        capsys, "host", "pair", "http://127.0.0.1:1", "main", "--json"
    )
    assert code == 1
    assert payload["error"]["code"] == "pairing_unreachable"
    assert any("daemon start --port" in step for step in payload["error"]["next_steps"])

    # Step 2: run a one-shot command locally, discovering exec in the help.
    exec_help = help_text(capsys, "exec", "--help")
    assert "--json" in exec_help
    code, payload = run_json(capsys, "exec", "--json", "--", "true")
    assert code == 0
    assert (payload["status"], payload["execution"], payload["exit_code"]) == (
        "completed",
        "finished",
        0,
    )
    assert payload["host"] == "local"


def test_agent_registers_and_reuses_a_command_from_help_alone(
    tmp_path: Path,
    snow_config: Path,
    capsys,
) -> None:
    import conftest

    dump = conftest.make_argvdump(tmp_path)

    root = help_text(capsys, "--help")
    assert "command" in root  # the reuse entry point is named in the quick path

    command_group = help_text(capsys, "command", "--help")
    assert "add" in command_group and "check" in command_group
    assert "run" in command_group

    # Step 1: command add, values substituted into the shown example; the
    # example's --host local is the only host commands accept.
    add_help = help_text(capsys, "command", "add", "--help")
    add_args = derive_example(add_help, "snow-agent command add")
    assert add_args[:2] == ["command", "add"]
    assert "--host" in add_args and "--bin" in add_args
    host_value = add_args[add_args.index("--host") + 1]
    assert host_value == "local"
    code, payload = run_json(
        capsys,
        "command",
        "add",
        "probe",
        "--host",
        host_value,
        "--bin",
        str(dump),
        "--json",
    )
    assert code == 0
    assert payload["ok"] is True
    assert payload["command"]["host"] == "local"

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
        "local",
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
    monkeypatch.setenv("PATH", str(empty_bin))  # no external tools available

    for path in (
        ("--help",),
        ("init", "--help"),
        ("skill", "--help"),
        ("upgrade", "--help"),
        ("host", "--help"),
        ("host", "pair", "--help"),
        ("host", "paired", "--help"),
        ("host", "unpair", "--help"),
        ("exec", "--help"),
        ("command", "run", "--help"),
        ("delegate", "--help"),
        ("delegate", "submit", "--help"),
        ("delegate", "config", "--help"),
        ("delegate", "targets", "--help"),
        ("task", "--help"),
        ("task", "list", "--help"),
        ("task", "show", "--help"),
        ("task", "cancel", "--help"),
        ("task", "append", "--help"),
        ("task", "pause", "--help"),
        ("task", "delete", "--help"),
        ("task", "resume", "--help"),
        ("task", "report", "--help"),
        ("daemon", "--help"),
        ("daemon", "start", "--help"),
        ("daemon", "stop", "--help"),
        ("daemon", "status", "--help"),
    ):
        assert run_cli(list(path)) == 0
    capsys.readouterr()  # discard the text helps collected above

    # The text help and the machine-readable contract come from one source for
    # every delivered command group.
    for path in (
        ("delegate", "submit"),
        ("delegate", "config"),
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


def test_agent_queues_and_inspects_a_project_from_help_alone(
    tmp_path: Path,
    snow_config: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    from snow_agent.core.agent_adapters import ProbeResult

    repo = make_repo(tmp_path / "repo")
    plan = tmp_path / "B.md"
    plan.write_text("Add src/feature.py with VALUE = 1.\n", encoding="utf-8")

    root = help_text(capsys, "--help")
    assert "delegate" in root and "task" in root and "daemon" in root
    group = help_text(capsys, "delegate", "--help")
    assert "submit" in group and "targets" in group

    submit_help = help_text(capsys, "delegate", "submit", "--help")
    assert "daemon_not_running" in submit_help
    submit = derive_example(submit_help, "snow-agent delegate submit")
    assert [arg for arg in submit if arg.startswith("--")] == [
        "--cwd", "--agent", "--title", "--file",
    ]
    title = "Add src/feature.py"
    args = [
        *submit[:2], "--cwd", str(repo), "--agent", "codex",
        "--title", title, "--file", str(plan), "--json",
    ]
    code, payload = run_json(capsys, *args)
    assert code == 1
    assert payload["error"]["code"] == "daemon_not_running"
    recovery = payload["error"]["next_steps"]
    assert any("daemon start" in step for step in recovery)

    daemon_group = help_text(capsys, "daemon", "--help")
    assert "start" in daemon_group and "status" in daemon_group and "stop" in daemon_group
    start_help = help_text(capsys, "daemon", "start", "--help")
    assert derive_example(start_help, "snow-agent daemon start")[:2] == ["daemon", "start"]
    status_help = help_text(capsys, "daemon", "status", "--help")
    assert "--json" in status_help
    status = derive_example(status_help, "snow-agent daemon status")
    code, payload = run_json(capsys, *status[:2], "--json")
    assert code == 0 and payload["running"] is False

    monkeypatch.setattr(
        "snow_agent.core.agent_adapters.probe_target",
        lambda agent: ProbeResult(agent, available=agent == "codex"),
    )
    targets_help = help_text(capsys, "delegate", "targets", "--help")
    targets_args = derive_example(targets_help, "snow-agent delegate targets")
    code, payload = run_json(capsys, *targets_args, "--json")
    assert code == 0
    assert [target["agent"] for target in payload["targets"] if target["available"]] == ["codex"]

    # Simulate scheduler availability, while letting the real CLI and store
    # create the task and keep it queued for inspection.
    monkeypatch.setattr("snow_agent.core.daemon_state.running_pid", lambda _base_dir: 1)
    code, payload = run_json(capsys, *args)
    assert code == 0
    task_id = payload["task_id"]
    show_help = help_text(capsys, "task", "show", "--help")
    show = derive_example(show_help, "snow-agent task show")
    code, payload = run_json(capsys, *show[:2], task_id, "--json")
    assert code == 0
    task = payload["task"]
    assert task["state"] == "queued"
    assert task["project"] == str(repo)
    assert task["title"] == title
    assert task["source_path"] == str(plan)


def test_agent_inspects_config_and_doctor_from_help_alone(
    tmp_path: Path,
    snow_config: Path,
    capsys,
) -> None:
    root = help_text(capsys, "--help")
    assert "config" in root and "doctor" in root

    config_group = help_text(capsys, "config", "--help")
    assert "path" in config_group and "show" in config_group

    # Step 1: config path from the shown example, --json from the leaf help.
    path_help = help_text(capsys, "config", "path", "--help")
    path_args = derive_example(path_help, "snow-agent config path")
    code, payload = run_json(capsys, *path_args, "--json")
    assert code == 0
    assert payload["config_dir"] == str(snow_config)
    assert not snow_config.exists()  # the read-only contract holds

    # Step 2: config show with a section discovered in the leaf help.
    show_help = help_text(capsys, "config", "show", "--help")
    assert "--section" in show_help and "models" in show_help
    code, payload = run_json(capsys, "config", "show", "--section", "models", "--json")
    assert code == 0
    assert payload["section"] == "models"

    # Step 3: doctor from the root help; the --only filter comes from the
    # leaf help and errors name the valid categories.
    doctor_help = help_text(capsys, "doctor", "--help")
    assert "--only" in doctor_help and "--network" in doctor_help and "--strict" in doctor_help
    code, payload = run_json(capsys, "doctor", "--only", "env", "--json")
    assert code == 0
    assert payload["mode"] == "offline"
    assert [category["id"] for category in payload["categories"]] == ["env"]
    code, payload = run_json(capsys, "doctor", "--only", "ghost", "--json")
    assert code == 1
    assert payload["error"]["code"] == "invalid_option_value"


def test_agent_automates_a_job_from_help_alone(
    tmp_path: Path,
    snow_config: Path,
    capsys,
) -> None:
    import conftest

    conftest.make_argvdump(tmp_path)
    probe_name = "probe"

    # The agent registers the collector command first (reuse path from the
    # existing command add flow), then builds the job on top of it.
    add_help = help_text(capsys, "command", "add", "--help")
    add_args = derive_example(add_help, "snow-agent command add")
    substituted = list(add_args)
    substituted[substituted.index("add") + 1] = probe_name  # the NAME argument
    substituted[substituted.index("--bin") + 1] = "/bin/echo"
    code, _payload = run_json(capsys, *substituted, "--json")
    assert code == 0

    job_group = help_text(capsys, "job", "--help")
    for sub in ("add", "list", "show", "run-now", "history", "remove"):
        assert sub in job_group

    add_job_help = help_text(capsys, "job", "add", "--help")
    assert "--every" in add_job_help and "--cron" in add_job_help
    assert "--filter-mode" in add_job_help and "--action-kind" in add_job_help
    import shlex

    example_line = next(
        line
        for line in shown_commands(add_job_help)
        if line.startswith("snow-agent job add")
    )
    # The example quotes its cron expression; the agent parses it like a
    # shell would instead of a bare whitespace split.
    args = shlex.split(example_line)[1:]
    # The example names a probe command; the agent substitutes its own.
    args = [probe_name if arg == "repo-status" else arg for arg in args]
    code, payload = run_json(capsys, *args, "--json")
    assert code == 0
    job = payload["job"]
    assert job["enabled"] is True
    assert job["next_run_at"] is not None

    list_help = help_text(capsys, "job", "list", "--help")
    list_args = derive_example(list_help, "snow-agent job list")
    code, payload = run_json(capsys, *list_args, "--json")
    assert code == 0
    assert [item["name"] for item in payload["jobs"]] == [job["name"]]

    show_help = help_text(capsys, "job", "show", "--help")
    show_args = derive_example(show_help, "snow-agent job show")
    code, payload = run_json(capsys, *show_args, "--json")
    assert code == 0
    assert payload["job"]["name"] == job["name"]

    run_now_help = help_text(capsys, "job", "run-now", "--help")
    run_now_args = derive_example(run_now_help, "snow-agent job run-now")
    code, payload = run_json(capsys, *run_now_args, "--json")
    assert code == 0
    assert payload["run"]["state"] in ("completed", "filtered")

    history_help = help_text(capsys, "job", "history", "--help")
    history_args = derive_example(history_help, "snow-agent job history")
    code, payload = run_json(capsys, *history_args, "--json")
    assert code == 0
    assert payload["runs"]

    remove_help = help_text(capsys, "job", "remove", "--help")
    remove_args = derive_example(remove_help, "snow-agent job remove")
    code, payload = run_json(capsys, *remove_args, "--json")
    assert code == 0
    assert payload["removed"] is True
