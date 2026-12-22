"""Tests for frozen standalone subprocess invocation and CLI internal dispatch."""

from __future__ import annotations

import sys

from snow_agent.core import runtime_exec, task_contract
from snow_agent.entrypoints import cli


def test_module_command_non_frozen(monkeypatch) -> None:
    monkeypatch.delattr(sys, "frozen", raising=False)
    assert runtime_exec.is_frozen() is False
    assert runtime_exec.module_command("snow_agent", "agent", "run") == [
        sys.executable,
        "-m",
        "snow_agent",
        "agent",
        "run",
    ]
    assert runtime_exec.module_command("snow_agent.runtime.daemon", "--run") == [
        sys.executable,
        "-m",
        "snow_agent.runtime.daemon",
        "--run",
    ]


def test_module_command_frozen(monkeypatch) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert runtime_exec.is_frozen() is True
    assert runtime_exec.module_command("snow_agent", "agent", "run", "--json") == [
        sys.executable,
        "agent",
        "run",
        "--json",
    ]
    assert runtime_exec.module_command("snow_agent.runtime.worker", "t-1") == [
        sys.executable,
        runtime_exec.INTERNAL_MODULE_FLAG,
        "snow_agent.runtime.worker",
        "t-1",
    ]


def test_cli_invocation_frozen(monkeypatch) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert task_contract.cli_invocation() == [sys.executable]


def test_cli_dispatches_internal_modules(monkeypatch) -> None:
    captured: list[tuple[str, list[str]]] = []

    from snow_agent.adapters import _cursor_launch
    from snow_agent.runtime import daemon, job_runner, worker

    monkeypatch.setattr(
        daemon,
        "main",
        lambda argv: captured.append(("daemon", list(argv))) or 11,
    )
    monkeypatch.setattr(
        worker,
        "main",
        lambda argv: captured.append(("worker", list(argv))) or 12,
    )
    monkeypatch.setattr(
        job_runner,
        "main",
        lambda argv: captured.append(("job_runner", list(argv))) or 13,
    )
    monkeypatch.setattr(
        _cursor_launch,
        "main",
        lambda argv=None: captured.append(("cursor", list(argv or []))) or 14,
    )

    assert cli.main([runtime_exec.INTERNAL_MODULE_FLAG, "snow_agent.runtime.daemon", "--run"]) == 11
    assert (
        cli.main([runtime_exec.INTERNAL_MODULE_FLAG, "snow_agent.runtime.worker", "task-1"]) == 12
    )
    assert (
        cli.main([runtime_exec.INTERNAL_MODULE_FLAG, "snow_agent.runtime.job_runner", "run-1"])
        == 13
    )
    assert (
        cli.main(
            [
                runtime_exec.INTERNAL_MODULE_FLAG,
                "snow_agent.adapters._cursor_launch",
                "grok",
                "--print",
            ]
        )
        == 14
    )
    assert captured == [
        ("daemon", [sys.argv[0], "--run"]),
        ("worker", [sys.argv[0], "task-1"]),
        ("job_runner", [sys.argv[0], "run-1"]),
        ("cursor", ["grok", "--print"]),
    ]


def test_cli_rejects_unknown_internal_module(capsys) -> None:
    rc = cli.main([runtime_exec.INTERNAL_MODULE_FLAG, "snow_agent.unknown"])
    assert rc == 2
    assert "unknown internal module" in capsys.readouterr().err
