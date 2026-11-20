"""Regression tests for CLI contract fixes: --format validation, -h alias,
--version, help-hint wording, and complete --json field documentation in
exec / command run help."""

from __future__ import annotations

import json

import pytest

from snow_agent import __version__
from snow_agent.cli.app import run_cli
from snow_agent.core.help import capability_json, render_text


def json_out(capsys, *args: str) -> tuple[int, dict]:
    code = run_cli(list(args))
    import json

    return code, json.loads(capsys.readouterr().out)


def test_delegate_submit_help_documents_both_workflows(capsys) -> None:
    code = run_cli(["delegate", "submit", "--help"])
    assert code == 0
    text = capsys.readouterr().out
    assert "--workflow" in text
    assert "code-change|free" in text
    assert "code-change" in text
    assert "free" in text
    assert "no git commit" in text
    assert "clean worktree" in text


def test_unknown_format_value_is_structured_error(capsys) -> None:
    code, payload = json_out(capsys, "help", "host", "--format", "xml", "--json")
    assert code == 1
    assert payload["ok"] is False
    assert payload["error"]["code"] == "invalid_option_value"
    assert "text" in payload["error"]["message"] and "json" in payload["error"]["message"]


def test_help_short_alias_is_accepted(capsys) -> None:
    code = run_cli(["host", "add", "-h"])
    out = capsys.readouterr().out
    assert code == 0
    assert "--ssh SSH_DESTINATION" in out


def test_help_alias_is_declared_in_capability_object() -> None:
    payload = capability_json(("exec",))
    help_opt = next(opt for opt in payload["options"] if opt["flag"] == "--help")
    assert help_opt["alias"] == "-h"
    text = render_text(("exec",))
    assert "--help, -h" in text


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


def test_root_unknown_option_help_hint_has_no_doubled_program_name(capsys) -> None:
    code = run_cli(["--nope"])
    captured = capsys.readouterr()
    assert code == 1
    assert "Unknown option '--nope'" in captured.err
    assert "Run 'snow-agent --help'" in captured.err
    assert "snow-agent snow-agent" not in captured.err


def test_root_version_text(capsys) -> None:
    code = run_cli(["--version"])
    out = capsys.readouterr().out
    assert code == 0
    assert out == f"snow-agent {__version__}\n"


def test_root_version_json(capsys) -> None:
    code = run_cli(["--version", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 0
    assert payload == {"schema_version": 1, "kind": "version", "version": __version__}


def test_version_is_declared_in_root_capability_and_help() -> None:
    payload = capability_json(())
    assert any(opt["flag"] == "--version" for opt in payload["options"])
    assert "--version" in render_text(())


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
    """host test probes never pass a cwd, so it must not claim the code."""
    payload = capability_json(("host", "test"))
    assert "cwd_not_found" not in {entry["code"] for entry in payload["errors"]}
