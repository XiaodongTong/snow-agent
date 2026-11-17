"""Tests for ``snow-agent skill``: help, install paths, and idempotency."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from snow_agent.cli.app import run_cli
from snow_agent.core.agent_adapters import adapter_registry
from snow_agent.core.skills import (
    _AGENT_SKILL_RELATIVE,
    SKILL_NAME,
    install_snow_skill,
    render_snow_skill_markdown,
    skill_install_agents,
    skill_path_for,
    skill_template_path,
)


def cli(capsys, *args: str) -> tuple[int, str, str]:
    code = run_cli(list(args))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def json_out(capsys, *args: str) -> tuple[int, dict]:
    code, out, _ = cli(capsys, *args)
    return code, json.loads(out)


@pytest.fixture
def fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return home


def test_skill_path_map_covers_all_adapters() -> None:
    # Every delegation target is advertised in the Skill body; only targets
    # with a verified Skill directory accept an install.
    assert set(_AGENT_SKILL_RELATIVE) <= set(adapter_registry())
    assert set(skill_install_agents()) == set(_AGENT_SKILL_RELATIVE)
    for agent in adapter_registry():
        if agent not in _AGENT_SKILL_RELATIVE:
            assert agent not in skill_install_agents()


def test_skill_template_is_reviewed_markdown() -> None:
    path = skill_template_path()
    assert path.is_file()
    text = path.read_text(encoding="utf-8")
    assert "{{DELEGATION_AGENT_PROSE}}" in text
    assert "{{DELEGATION_AGENT_BULLETS}}" in text
    assert "name: snow" in text
    assert "--help" in text


def test_render_substitutes_placeholders_only() -> None:
    rendered = render_snow_skill_markdown()
    assert "{{DELEGATION_AGENT_PROSE}}" not in rendered
    assert "{{DELEGATION_AGENT_BULLETS}}" not in rendered
    assert "name: snow" in rendered
    for agent in adapter_registry():
        assert f"- `{agent}`" in rendered
    assert "Codex" in rendered
    assert "Claude Code" in rendered


def test_root_help_lists_skill(capsys) -> None:
    code, out, _ = cli(capsys, "--help")
    assert code == 0
    assert "skill" in out


def test_skill_help_is_offline_json(capsys) -> None:
    code, payload = json_out(capsys, "help", "skill", "--format", "json")
    assert code == 0
    assert payload["kind"] == "capability"
    assert payload["path"] == ["skill"]
    assert payload["usage"] == "snow-agent skill [AGENT...]"
    assert any(arg["name"] == "AGENT" and not arg["required"] for arg in payload["arguments"])
    assert any(err["code"] == "unknown_agent" for err in payload["errors"])


def test_install_all_agents_under_home(fake_home: Path, capsys) -> None:
    expected = render_snow_skill_markdown()
    code, payload = json_out(capsys, "skill", "--json")
    assert code == 0
    assert payload["ok"] is True
    installations = payload["installations"]
    assert [item["agent"] for item in installations] == list(skill_install_agents())
    for item in installations:
        assert item["status"] == "created"
        path = Path(item["path"])
        assert path.is_file()
        assert path == skill_path_for(item["agent"], home=fake_home)
        text = path.read_text(encoding="utf-8")
        assert text == expected
        assert "name: snow" in text
        for agent in skill_install_agents():
            assert f"`{agent}`" in text
        assert "--help" in text
        assert "delegate targets" in text


def test_install_selective_agents(fake_home: Path, capsys) -> None:
    code, payload = json_out(capsys, "skill", "claude-code", "codex", "--json")
    assert code == 0
    agents = [item["agent"] for item in payload["installations"]]
    assert agents == ["claude-code", "codex"]
    assert skill_path_for("claude-code", home=fake_home).is_file()
    assert skill_path_for("codex", home=fake_home).is_file()
    assert not skill_path_for("opencode", home=fake_home).exists()
    # Body still lists every delivered target, not only the install destinations.
    text = skill_path_for("codex", home=fake_home).read_text(encoding="utf-8")
    for agent in skill_install_agents():
        assert f"- `{agent}`" in text


def test_install_dedupes_repeated_agents(fake_home: Path, capsys) -> None:
    code, payload = json_out(capsys, "skill", "zcode", "zcode", "--json")
    assert code == 0
    assert len(payload["installations"]) == 1
    assert payload["installations"][0]["agent"] == "zcode"


def test_install_is_idempotent_overwrite(fake_home: Path, capsys) -> None:
    code, first = json_out(capsys, "skill", "opencode", "--json")
    assert code == 0
    assert first["installations"][0]["status"] == "created"
    path = Path(first["installations"][0]["path"])
    path.write_text("stale\n", encoding="utf-8")

    code, second = json_out(capsys, "skill", "opencode", "--json")
    assert code == 0
    assert second["installations"][0]["status"] == "updated"
    assert path.read_text(encoding="utf-8") == render_snow_skill_markdown()


def test_unknown_agent_returns_structured_error(fake_home: Path, capsys) -> None:
    code, payload = json_out(capsys, "skill", "no-such-agent", "--json")
    assert code == 1
    assert payload["ok"] is False
    assert payload["error"]["code"] == "unknown_agent"


def test_unsupported_skill_agent_returns_structured_error(
    fake_home: Path, capsys
) -> None:
    # cursor is a delivered delegation target but has no verified Skill
    # install location, so an explicit install attempt fails structured.
    code, payload = json_out(capsys, "skill", "cursor", "--json")
    assert code == 1
    assert payload["ok"] is False
    assert payload["error"]["code"] == "skill_target_unsupported"
    assert not (fake_home / ".cursor").exists()


def test_mixed_install_list_fails_without_partial_write(
    fake_home: Path, capsys
) -> None:
    code, payload = json_out(capsys, "skill", "claude-code", "cursor", "--json")
    assert code == 1
    assert payload["ok"] is False
    assert payload["error"]["code"] == "skill_target_unsupported"
    assert not skill_path_for("claude-code", home=fake_home).exists()


def test_text_output_lists_paths(fake_home: Path, capsys) -> None:
    code, out, _ = cli(capsys, "skill", "antigravity")
    assert code == 0
    assert "antigravity" in out
    assert str(skill_path_for("antigravity", home=fake_home)) in out
    assert "created" in out


def test_install_snow_skill_unit_helper(fake_home: Path) -> None:
    result = install_snow_skill(["codex"], home=fake_home)
    path = Path(result["installations"][0]["path"])
    assert path.name == "SKILL.md"
    assert path.parent.name == SKILL_NAME
    assert path.is_relative_to(fake_home / ".agents" / "skills")
