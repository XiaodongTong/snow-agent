"""Baseline tests for the CLI layer: help, JSON structure and exit codes."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from snow_agent import __version__
from snow_agent.cli.app import run_cli
from snow_agent.core.help import capability_json, render_text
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
    assert "daemon start" in out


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
    code, out, _ = cli(capsys, "job", "--help")
    assert code == 0
    assert "add" in out and "remove" in out and "history" in out and "run-now" in out
    code, out, _ = cli(capsys, "job", "add", "--help")
    assert code == 0
    assert "--spec" in out
    assert "EXAMPLES" in out and "OUTPUT" in out and "ERRORS" in out


def test_help_command_is_offline_json(capsys) -> None:
    code, payload = json_out(capsys, "help", "job", "add", "--format", "json")
    assert code == 0
    assert payload["kind"] == "capability"
    assert payload["path"] == ["job", "add"]
    assert payload["usage"].startswith("snow-agent job add NAME --spec FILE")
    assert any(opt["flag"] == "--spec" and opt["required"] for opt in payload["options"])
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
    code, payload = json_out(capsys, "help", "job", "--format", "xml", "--json")
    assert code == 1
    assert payload["ok"] is False
    assert payload["error"]["code"] == "invalid_option_value"
    assert "text" in payload["error"]["message"] and "json" in payload["error"]["message"]


def test_help_short_alias_is_accepted(capsys) -> None:
    code, out, _ = cli(capsys, "job", "add", "-h")
    assert code == 0
    assert "--spec" in out


def test_help_alias_is_declared_in_capability_object() -> None:
    payload = capability_json(("-p",))
    help_opt = next(opt for opt in payload["options"] if opt["flag"] == "--help")
    assert help_opt["alias"] == "-h"
    text = render_text(("-p",))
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


# ---- delegate models / model selection -------------------------------------


def test_delegate_config_offline_discovery(capsys, config: Path, monkeypatch) -> None:
    monkeypatch.setenv("PATH", "")
    code, help_text, _ = cli(capsys, "delegate", "--help")
    assert code == 0 and "config.yaml" in help_text and "config " in help_text
    code, payload = json_out(capsys, "delegate", "config", "--agent", "zcode", "--json")
    assert code == 0 and not config.exists()
    info = payload["task_config"]
    assert info["path"] == str(config / "config.yaml")
    assert info["exists"] is False and info["entries"] == []
    assert info["key"] == "zcode" and info["example_yaml"].startswith("task_config:\n  zcode:")
    assert info["required_fields"] == ["model"] and info["optional_fields"] == ["effort"]
    assert info["models_command"] == "snow-agent delegate models --agent zcode --json"


def test_delegate_config_preserves_alias_and_checks_order(capsys, config: Path) -> None:
    config.mkdir()
    path = config / "config.yaml"
    contents = (
        "task_config:\n  cursor:\n    - {model: future, effort: high, fast: true}\n"
        "    - {model: backup}\n  zcode: [{model: private-value, fast: true}]\n"
    )
    path.write_text(contents)
    code, payload = json_out(capsys, "delegate", "config", "--agent", "grok", "--json")
    assert code == 0
    info = payload["task_config"]
    assert info["exists"] and info["key"] == "cursor"
    assert info["entries"] == [{"model": "future", "effort": "high", "fast": True}, {"model": "backup"}]
    assert "fast" in info["optional_fields"] and "provider" not in info["optional_fields"]
    code, out, _ = cli(capsys, "delegate", "config", "--agent", "grok-build")
    assert code == 0 and "cursor:" in out and "effort: high" in out and "private-value" not in out
    code, error = json_out(capsys, "delegate", "config", "--agent", "zcode", "--json")
    assert code != 0 and error["error"]["code"] == "task_config_invalid"
    assert error["error"]["details"]["path"] == str(path)
    assert "private-value" not in str(error) and path.read_text() == contents
    code, error = json_out(capsys, "delegate", "config", "--agent", "unknown", "--json")
    assert code != 0 and error["error"]["code"] == "unknown_agent"


def test_delegate_models_json_envelope(capsys, config: Path, monkeypatch) -> None:
    from snow_agent.core import services

    captured: dict = {}

    def fake_delegate_models(agent: str) -> dict:
        captured.update(agent=agent)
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
    assert captured == {"agent": "codex"}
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
        lambda agent: {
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
    monkeypatch.setattr(services, "delegate_models", lambda agent: confirmed_catalog)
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
    monkeypatch.setattr(services, "delegate_models", lambda agent: unknown_catalog)
    code, out, _ = cli(capsys, "delegate", "models", "--agent", "zcode")
    assert code == 0
    assert "status: query_failed" in out
    assert "candidates: GLM-5.3-Flash, GLM-5.2, GLM-5-Turbo" in out
    assert "Coding Plan (Team) (account:zai-team-coding-plan)" in out
    assert "default: Coding Plan (Team) (account:zai-team-coding-plan) / GLM-5.3 / reasoning=high [confirmed]" in out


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
