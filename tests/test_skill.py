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

# Literal install targets. Do not derive this from the production path table:
# a missing cursor entry must fail even if that table is the source of the bug.
DELIVERED_SKILL_AGENTS = (
    "codex",
    "opencode",
    "claude-code",
    "antigravity",
    "zcode",
    "cursor",
    "grok",
    "grok-build",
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
    assert skill_install_agents() == DELIVERED_SKILL_AGENTS
    assert "cursor" in skill_install_agents()
    assert set(skill_install_agents()) == set(adapter_registry()) - {"snow"}
    assert set(_AGENT_SKILL_RELATIVE) == set(adapter_registry()) - {"snow"}
    assert _AGENT_SKILL_RELATIVE["cursor"] == (".agents", "skills")
    assert _AGENT_SKILL_RELATIVE["codex"] == (".agents", "skills")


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
    assert "delegate config --agent zcode --json" in rendered
    assert "delegate models --agent zcode --json" in rendered
    assert "delegate models --agent snow --json" in rendered
    assert "delegate submit --agent snow" in rendered


def test_skill_snow_locates_builtin_without_shadowing_it(fake_home: Path, capsys) -> None:
    code, payload = json_out(capsys, "skill", "snow", "--json")
    assert code == 0
    assert payload["installations"] == [
        {
            "agent": "snow", "path": str(skill_template_path()),
            "status": "builtin", "shared_with": [],
        }
    ]
    assert not list(fake_home.rglob("SKILL.md"))


def test_skill_documents_coding_submission_boundary() -> None:
    """Coding delegation is submit-and-done; tracking stays user-initiated."""
    for text in (
        skill_template_path().read_text(encoding="utf-8"),
        render_snow_skill_markdown(),
    ):
        flat = " ".join(text.split())
        assert "--workflow coding" in flat
        assert (
            "the delegating agent's work is done when the task is "
            "successfully submitted" in flat
        )
        assert "successfully submitted task IDs" in flat
        assert "do not track, poll, or wait" in flat
        assert "`snow-agent task list`" in flat
        assert "`snow-agent task show`" in flat
        assert "when the user asks to check or manage delegated tasks" in flat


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


def test_install_all_agents_under_home(fake_home: Path, capsys, monkeypatch) -> None:
    expected = render_snow_skill_markdown()
    writes = _spy_writes(monkeypatch)
    code, payload = json_out(capsys, "skill", "--json")
    assert code == 0
    assert payload["ok"] is True
    installations = payload["installations"]
    assert [item["agent"] for item in installations] == list(DELIVERED_SKILL_AGENTS)
    assert "cursor" in {item["agent"] for item in installations}
    assert len(installations) == len(DELIVERED_SKILL_AGENTS)
    paths = {item["path"] for item in installations}
    assert len(paths) == 5
    by_agent = {item["agent"]: item for item in installations}
    assert by_agent["codex"]["path"] == by_agent["cursor"]["path"]
    assert by_agent["codex"]["status"] == by_agent["cursor"]["status"] == "created"
    assert by_agent["codex"]["shared_with"] == ["cursor", "grok", "grok-build"]
    assert by_agent["cursor"]["shared_with"] == ["codex", "grok", "grok-build"]
    shared = Path(by_agent["codex"]["path"])
    assert _write_count(writes, shared) == 1
    for agent in ("opencode", "claude-code", "antigravity", "zcode"):
        assert by_agent[agent]["shared_with"] == []
        assert by_agent[agent]["path"] != by_agent["codex"]["path"]
        assert _write_count(writes, Path(by_agent[agent]["path"])) == 1
    for item in installations:
        assert item["status"] == "created"
        path = Path(item["path"])
        assert path.is_file()
        assert path == skill_path_for(item["agent"], home=fake_home)
        text = path.read_text(encoding="utf-8")
        assert text == expected
        assert "name: snow" in text
        for agent in adapter_registry():
            assert f"`{agent}`" in text
        assert "--help" in text
        assert "delegate targets" in text


def test_install_selective_agents(fake_home: Path, capsys) -> None:
    code, payload = json_out(capsys, "skill", "claude-code", "codex", "--json")
    assert code == 0
    installations = payload["installations"]
    assert [item["agent"] for item in installations] == ["claude-code", "codex"]
    assert installations[0]["shared_with"] == []
    assert installations[1]["shared_with"] == ["cursor", "grok", "grok-build"]
    assert skill_path_for("claude-code", home=fake_home).is_file()
    assert skill_path_for("codex", home=fake_home).is_file()
    assert not skill_path_for("opencode", home=fake_home).exists()
    # Body still lists every delivered target, not only the install destinations.
    text = skill_path_for("codex", home=fake_home).read_text(encoding="utf-8")
    for agent in adapter_registry():
        assert f"- `{agent}`" in text


@pytest.mark.parametrize("agent", ["cursor", "grok", "grok-build"])
def test_install_one_grok_name_marks_the_shared_path(
    fake_home: Path, capsys, monkeypatch, agent: str
) -> None:
    writes = _spy_writes(monkeypatch)
    code, payload = json_out(capsys, "skill", agent, "--json")
    assert code == 0
    installations = payload["installations"]
    assert [item["agent"] for item in installations] == [agent]
    item = installations[0]
    assert item["status"] == "created"
    assert item["shared_with"] == [
        name for name in ("codex", "cursor", "grok", "grok-build") if name != agent
    ]
    path = Path(item["path"])
    assert path == skill_path_for("cursor", home=fake_home)
    assert path == skill_path_for("codex", home=fake_home)
    assert path.read_text(encoding="utf-8") == render_snow_skill_markdown()
    assert _write_count(writes, path) == 1
    assert not skill_path_for("opencode", home=fake_home).exists()


@pytest.mark.parametrize(
    "args",
    [
        ("codex", "cursor"),
        ("cursor", "codex"),
    ],
)
def test_install_codex_and_cursor_writes_shared_file_once(
    fake_home: Path, capsys, monkeypatch, args: tuple[str, ...]
) -> None:
    writes = _spy_writes(monkeypatch)
    code, payload = json_out(capsys, "skill", *args, "--json")
    assert code == 0
    installations = payload["installations"]
    assert [item["agent"] for item in installations] == list(args)
    assert len(installations) == 2
    assert installations[0]["path"] == installations[1]["path"]
    assert installations[0]["status"] == installations[1]["status"] == "created"
    by_agent = {item["agent"]: item for item in installations}
    assert by_agent["codex"]["shared_with"] == ["cursor", "grok", "grok-build"]
    assert by_agent["cursor"]["shared_with"] == ["codex", "grok", "grok-build"]
    path = Path(installations[0]["path"])
    assert path == skill_path_for("codex", home=fake_home)
    assert _write_count(writes, path) == 1
    assert path.read_text(encoding="utf-8") == render_snow_skill_markdown()


def test_install_dedupes_repeated_agents(fake_home: Path, capsys, monkeypatch) -> None:
    code, payload = json_out(capsys, "skill", "zcode", "zcode", "--json")
    assert code == 0
    assert len(payload["installations"]) == 1
    assert payload["installations"][0]["agent"] == "zcode"
    assert payload["installations"][0]["shared_with"] == []

    writes = _spy_writes(monkeypatch)
    code, shared = json_out(capsys, "skill", "codex", "cursor", "codex", "--json")
    assert code == 0
    assert [item["agent"] for item in shared["installations"]] == ["codex", "cursor"]
    path = skill_path_for("codex", home=fake_home)
    assert _write_count(writes, path) == 1


def test_install_is_idempotent_overwrite(fake_home: Path, capsys) -> None:
    code, first = json_out(capsys, "skill", "opencode", "--json")
    assert code == 0
    assert first["installations"][0]["status"] == "created"
    assert first["installations"][0]["shared_with"] == []
    path = Path(first["installations"][0]["path"])
    path.write_text("stale\n", encoding="utf-8")

    code, second = json_out(capsys, "skill", "opencode", "--json")
    assert code == 0
    assert second["installations"][0]["status"] == "updated"
    assert path.read_text(encoding="utf-8") == render_snow_skill_markdown()


def test_shared_path_status_ignores_argument_order(
    fake_home: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, created = json_out(capsys, "skill", "cursor", "codex", "--json")
    assert code == 0
    assert [item["status"] for item in created["installations"]] == ["created", "created"]
    path = Path(created["installations"][0]["path"])

    writes = _spy_writes(monkeypatch)
    code, updated = json_out(capsys, "skill", "codex", "cursor", "--json")
    assert code == 0
    assert [item["agent"] for item in updated["installations"]] == ["codex", "cursor"]
    assert [item["status"] for item in updated["installations"]] == ["updated", "updated"]
    assert _write_count(writes, path) == 1

    path.write_text("stale\n", encoding="utf-8")
    writes.clear()
    code, restored = json_out(capsys, "skill", "cursor", "codex", "--json")
    assert code == 0
    assert [item["status"] for item in restored["installations"]] == ["updated", "updated"]
    assert path.read_text(encoding="utf-8") == render_snow_skill_markdown()
    assert restored["installations"][0]["path"] == restored["installations"][1]["path"]
    assert _write_count(writes, path) == 1


def test_unknown_agent_returns_structured_error(fake_home: Path, capsys) -> None:
    code, payload = json_out(capsys, "skill", "no-such-agent", "--json")
    assert code == 1
    assert payload["ok"] is False
    assert payload["error"]["code"] == "unknown_agent"


def test_mixed_install_list_fails_without_partial_write(
    fake_home: Path, capsys
) -> None:
    code, payload = json_out(capsys, "skill", "claude-code", "no-such-agent", "--json")
    assert code == 1
    assert payload["ok"] is False
    assert payload["error"]["code"] == "unknown_agent"
    assert not skill_path_for("claude-code", home=fake_home).exists()
    assert not skill_path_for("codex", home=fake_home).exists()


def test_text_output_lists_paths(fake_home: Path, capsys) -> None:
    code, out, _ = cli(capsys, "skill", "antigravity")
    assert code == 0
    path = skill_path_for("antigravity", home=fake_home)
    assert "Installed snow Skill into 1 agent(s):" in out
    assert f"  antigravity: {path} (created)" in out
    assert "shared with" not in out
    assert "next: snow-agent --help" in out
    assert "next: snow-agent delegate targets" in out


def test_text_output_default_lists_all_names_and_shared_mark(
    fake_home: Path, capsys
) -> None:
    code, out, _ = cli(capsys, "skill")
    assert code == 0
    assert "Installed snow Skill into 8 agent(s):" in out
    shared = skill_path_for("codex", home=fake_home)
    assert shared == skill_path_for("cursor", home=fake_home)
    assert f"  codex: {shared} (created; shared with cursor, grok, grok-build)" in out
    assert f"  cursor: {shared} (created; shared with codex, grok, grok-build)" in out
    for agent in ("opencode", "claude-code", "antigravity", "zcode"):
        path = skill_path_for(agent, home=fake_home)
        assert f"  {agent}: {path} (created)" in out
    assert "next: snow-agent --help" in out
    assert "next: snow-agent delegate targets" in out


def test_text_output_cursor_only(fake_home: Path, capsys) -> None:
    code, out, _ = cli(capsys, "skill", "cursor")
    assert code == 0
    path = skill_path_for("cursor", home=fake_home)
    assert "Installed snow Skill into 1 agent(s):" in out
    assert f"  cursor: {path} (created; shared with codex, grok, grok-build)" in out
    assert "codex:" not in out


def test_skill_help_documents_all_names_and_shared_path(capsys) -> None:
    code, out, _ = cli(capsys, "skill", "--help")
    assert code == 0
    for agent in DELIVERED_SKILL_AGENTS:
        assert agent in out
    assert "shared_with" in out
    assert "~/.agents/skills" in out
    assert "cursor has no verified" not in out

    code, payload = json_out(capsys, "skill", "--help", "--json")
    assert code == 0
    assert payload["kind"] == "capability"
    assert payload["path"] == ["skill"]
    argument_help = payload["arguments"][0]["help"]
    for agent in DELIVERED_SKILL_AGENTS:
        assert agent in argument_help
    assert "shared_with" in payload["output"]
    assert "~/.agents/skills" in payload["side_effects"]
    assert "cursor" in payload["side_effects"]
    assert "codex and the Grok Build names" in payload["side_effects"]
    rendered = json.dumps(payload)
    assert "no verified Skill install location yet" not in rendered


def test_install_snow_skill_unit_helper(fake_home: Path) -> None:
    result = install_snow_skill(["codex"], home=fake_home)
    item = result["installations"][0]
    path = Path(item["path"])
    assert path.name == "SKILL.md"
    assert path.parent.name == SKILL_NAME
    assert path.is_relative_to(fake_home / ".agents" / "skills")
    assert item["shared_with"] == ["cursor", "grok", "grok-build"]
    assert len(result["installations"]) == 1


def _spy_writes(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    writes: list[Path] = []
    original = Path.write_text

    def spy(self: Path, *args, **kwargs):
        writes.append(self)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", spy)
    return writes


def _write_count(writes: list[Path], path: Path) -> int:
    return sum(1 for item in writes if item == path)
