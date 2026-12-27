"""Coverage for the bundled built-in `browser` skill and `browser` subagent role."""

from __future__ import annotations

import asyncio
import json
from importlib.resources import files
from pathlib import Path

import pytest
import yaml

from snow_agent.core import agent_loop
from snow_agent.core.agent_capability_tools import AgentTools
from snow_agent.core.agent_loop import AgentSession, ToolCallFinished, TurnFinished
from snow_agent.core.agent_models import ModelEntry
from snow_agent.core.agent_plan import AUTO, PLAN
from snow_agent.core.agent_prompt import DEFAULT_SYSTEM_PROMPT, subagent_system_prompt
from snow_agent.core.agent_skills import (
    builtin_skills_dir,
    discover_skills,
    project_skills_dir,
    skill_body,
)
from snow_agent.core.agent_subagent_roles import load_subagent_roles, plan_roles
from snow_agent.core.errors import SnowError
from snow_agent.core.model_messages import (
    AssistantDone,
    NeutralMessage,
    StreamDone,
    TextDelta,
    TextPart,
    ToolCall,
    ToolCallPart,
    ToolResultPart,
)

ENTRY = ModelEntry(
    "local/test",
    "local",
    "openai",
    "https://example.invalid/v1",
    "test",
    Path("key"),
)

FULL_TOOLS = ("Glob", "Grep", "Read", "Write", "Edit", "Bash", "WebFetch", "WebSearch")
RETIRED_TOOLS = frozenset({"Subagent", "Skill", "SkillCreate", "Snow"})


def _install_adapter(monkeypatch: pytest.MonkeyPatch, script) -> None:
    class Adapter:
        def __init__(self, entry, session_id=None):
            self.entry = entry

        async def stream(self, history, schemas, key, *, thinking=None):
            response = await script(self.entry, tuple(history), schemas, key, thinking)
            if isinstance(response, str):
                yield TextDelta(response)
                parts = (TextPart(response),)
            else:
                calls = tuple(response)
                for tool_call in calls:
                    yield tool_call
                parts = tuple(
                    ToolCallPart(c.call_id, c.name, c.arguments, json.dumps(c.arguments))
                    for c in calls
                )
            yield AssistantDone(NeutralMessage("assistant", parts))
            yield StreamDone()

    monkeypatch.setattr(agent_loop, "build_adapter", Adapter)


def _results(history: tuple[NeutralMessage, ...]) -> dict[str, dict]:
    return {
        part.call_id: json.loads(part.content)
        for message in history
        for part in message.parts
        if isinstance(part, ToolResultPart)
    }


def _tool_events(events: list) -> dict[str, dict]:
    return {
        event.call_id: event.result for event in events if isinstance(event, ToolCallFinished)
    }


async def _run_turn(session: AgentSession, task: str) -> list:
    return [event async for event in session.run_turn(task, "test-secret")]


# ---- built-in browser skill ---------------------------------------------------------


def test_action_and_login_defaults_reach_main_and_previously_installed_roles() -> None:
    for prompt in (DEFAULT_SYSTEM_PROMPT, subagent_system_prompt("Existing browser role")):
        assert "Handle setup and recovery yourself" in prompt
        assert "Do not hand the user shell commands" in prompt
        assert "isolated browser only on explicit user request" in prompt
        assert "run snow browser connect yourself" in prompt
        assert "retry the pending action in the same session" in prompt


def test_builtin_browser_skill_materializes_and_resolves(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    config = tmp_path / "cfg"
    workspace.mkdir()
    config.mkdir()

    catalog = discover_skills(workspace, config)
    entry = catalog.find("browser")
    assert entry is not None
    assert entry.source == "builtin"
    assert "Reuse login state" in entry.description
    assert "only on explicit user request" in entry.description
    assert entry.path == builtin_skills_dir(config) / "browser" / "SKILL.md"
    assert entry.path.is_file()
    assert entry.target == entry.path

    tools = AgentTools(workspace, config_dir=config)
    primer = tools.primer()
    assert f"- browser [builtin] {entry.path}: {entry.description}" in primer

    invocation = tools.resolve_skill("/browser open https://example.com")
    assert invocation is not None
    assert invocation.name == "browser"
    assert invocation.source == "builtin"
    assert invocation.text.splitlines()[0] == "/browser open https://example.com"
    assert f'Skill "browser" [builtin] ({entry.path.parent}).' in invocation.text
    assert "# browser" in invocation.text

    # Direct Read of the materialized SKILL.md matches skill_body().
    read = tools.execute("Read", {"file_path": str(entry.path)})
    assert read["ok"] is True
    read_text = "\n".join(line["text"] for line in read["data"]["lines"])
    assert read_text.strip() == skill_body(entry).strip()


def test_builtin_browser_skill_documents_cli_contract_and_safety_rules(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    config = tmp_path / "cfg"
    workspace.mkdir()
    config.mkdir()

    entry = discover_skills(workspace, config).find("browser")
    assert entry is not None
    body = skill_body(entry)
    normalized = " ".join(body.split())

    for required in (
        "snow browser status",
        "snow browser setup",
        "snow browser connect [--mode auto|cdp|extension]",
        "snow browser run [--session NAME] [--attach auto|cdp|extension|none]"
        " [--isolated] -- <playwright-cli args...>",
        "snow browser clean [--session NAME] [--all]",
        "chrome://inspect/#remote-debugging",
        "<config_dir>/browser/sessions/<session>/",
        "open <url>",
        "snapshot",
        "click <ref>",
        "fill <ref> <value>",
        "type <text>",
        "press <key>",
        "screenshot",
        "console",
        "network",
        "tab-list",
        "tab-new",
        "tab-select <n>",
        "tab-close",
        "eval <expr>",
    ):
        assert required in normalized, f"missing contract text: {required}"

    # Workflow & safety rules.
    assert ".yml" in body and "Read" in body and "Grep" in body
    assert ".png" in body
    assert "never close" in body.lower()
    assert "captcha" in body.lower()
    assert "grants no extra" in normalized.lower()
    assert "Never ask the user to run shell commands" in normalized
    assert "retry the pending action automatically" in normalized


def test_project_browser_skill_overrides_builtin(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    config = tmp_path / "cfg"
    workspace.mkdir()
    config.mkdir()

    override_dir = project_skills_dir(workspace) / "browser"
    override_dir.mkdir(parents=True)
    (override_dir / "SKILL.md").write_text(
        "---\nname: browser\ndescription: Custom project browser workflow.\n---\n\n# custom\n",
        encoding="utf-8",
    )

    entry = discover_skills(workspace, config).find("browser")
    assert entry is not None
    assert entry.source == "project"
    assert entry.description == "Custom project browser workflow."


# ---- built-in browser subagent role -------------------------------------------------


def test_shipped_browser_role_template_matches_schema() -> None:
    raw_text = (
        files("snow_agent.core").joinpath("subagent_roles/browser.yaml").read_text(encoding="utf-8")
    )
    data = yaml.safe_load(raw_text)
    assert isinstance(data, dict)
    assert set(data) == {"description", "model", "thinking", "tools", "system_prompt", "tag"}
    assert data["model"] == "default"
    assert data["thinking"] == "default"
    assert data["tools"] == ["Bash", "Read", "Grep", "Glob"]
    assert not (set(data["tools"]) & RETIRED_TOOLS)
    assert isinstance(data["description"], str) and data["description"].strip()
    assert isinstance(data["tag"], str) and data["tag"].strip()

    prompt = " ".join(data["system_prompt"].split())
    for fragment in (
        "snow browser",
        "existing signed-in browser",
        "Only use isolation on explicit user request",
        "snapshot",
        "ref",
        "screenshot",
        "Read",
        "console",
        "network",
        "tab-close",
        "CAPTCHA",
    ):
        assert fragment in prompt, f"missing system_prompt guidance: {fragment}"


def test_browser_role_seeds_loads_and_preserves_user_edits(tmp_path: Path) -> None:
    config = tmp_path / "cfg"
    roles = load_subagent_roles(config, FULL_TOOLS)
    assert set(roles.roles) == {"browser", "explore", "general"}

    browser = roles.get("browser")
    assert browser.id == "browser"
    assert browser.path == config / "subagent" / "browser" / "config.yaml"
    assert browser.path.is_file()
    assert browser.model == "default"
    assert browser.thinking == "default"
    assert browser.tools == frozenset({"Bash", "Read", "Grep", "Glob"})
    assert browser.tag == "cyan"
    assert f"- browser: {browser.description}" in roles.schema()["description"]

    # Existing user edits to browser/config.yaml are never overwritten by reseeding.
    custom = yaml.safe_dump(
        {
            "description": "User-customized browser role",
            "model": "default",
            "thinking": "default",
            "tools": ["Bash", "Read"],
            "system_prompt": "Custom browser prompt.",
            "tag": "cyan",
        }
    )
    browser.path.write_text(custom, encoding="utf-8")
    reloaded = load_subagent_roles(config, FULL_TOOLS)
    assert reloaded.get("browser").description == "User-customized browser role"
    assert reloaded.get("browser").tools == frozenset({"Bash", "Read"})


def test_plan_roles_excludes_browser_and_keeps_auto_view_intact(tmp_path: Path) -> None:
    config = tmp_path / "cfg"
    roles = load_subagent_roles(config, FULL_TOOLS)
    visible = plan_roles(roles)

    assert "browser" not in visible.roles
    assert "browser:" not in visible.schema()["description"]
    with pytest.raises(SnowError) as captured:
        visible.get("browser")
    assert captured.value.code == "subagent_role_not_allowed"
    assert "Plan mode" in captured.value.message

    # Original Auto view remains untouched.
    assert "browser" in roles.roles
    assert roles.roles["browser"].tools == frozenset({"Bash", "Read", "Grep", "Glob"})


def test_browser_subagent_enforces_tools_and_plan_mode_in_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "ws"
    config = tmp_path / "cfg"
    workspace.mkdir()
    config.mkdir()

    seen_child_schemas: list[set[str]] = []
    seen_child_system: list[str] = []

    async def script(entry, history, schemas, key, thinking):
        del entry, key, thinking
        names = {schema["name"] for schema in schemas}
        if history[0].role == "system" and "snow browser" in history[0]["content"]:
            seen_child_schemas.append(names)
            seen_child_system.append(history[0]["content"])
            paired = _results(history)
            if not paired:
                return [
                    ToolCall("try-write", "Write", {"file_path": "bad.txt", "content": "x"}),
                    ToolCall("try-sub", "Subagent", {"role": "explore", "task": "nested"}),
                    ToolCall("ok-bash", "Bash", {"command": "echo browser-child-ok"}),
                ]
            assert paired["try-write"]["error"]["code"] == "unknown_tool"
            assert paired["try-sub"]["error"]["code"] == "unknown_tool"
            assert paired["ok-bash"]["ok"] is True
            assert "browser-child-ok" in paired["ok-bash"]["data"]["stdout"]
            return "Findings: page OK; errors: none; screenshots: none."

        paired = _results(history)
        if not paired:
            return [ToolCall("run-browser", "Subagent", {"role": "browser", "task": "check ui"})]
        return "parent finished"

    _install_adapter(monkeypatch, script)
    tools = AgentTools(workspace, config_dir=config)

    # Auto mode: browser subagent runs with Bash/Read/Grep/Glob only and sees builtin browser skill.
    auto_session = AgentSession(ENTRY, tools, primer=tools.primer())
    events = asyncio.run(_run_turn(auto_session, "verify the page"))
    assert isinstance(events[-1], TurnFinished)
    assert events[-1].reply == "parent finished"
    assert seen_child_schemas == [{"Bash", "Read", "Grep", "Glob"}] * 2
    assert len(seen_child_system) == 2
    assert _tool_events(events)["run-browser"]["ok"] is True
    assert _tool_events(events)["run-browser"]["data"]["role"] == "browser"
    assert not (workspace / "bad.txt").exists()

    # Subagent child toolset retains the builtin browser skill (only builtin snow is excluded).
    child_tools = tools.for_subagent(frozenset({"Bash", "Read", "Grep", "Glob"}))
    assert child_tools.list_skills().find("browser") is not None
    assert child_tools.list_skills().find("snow") is None

    # Plan mode: browser role is hidden from schema and rejected if invoked.
    tools.set_mode(PLAN)
    plan_session = AgentSession(ENTRY, tools, primer=tools.primer())
    subagent_schema = next(s for s in plan_session._schemas() if s["name"] == "Subagent")
    assert "browser:" not in subagent_schema["description"]
    plan_events = asyncio.run(_run_turn(plan_session, "plan a check"))
    assert isinstance(plan_events[-1], TurnFinished)
    assert _tool_events(plan_events)["run-browser"]["error"]["code"] == "subagent_role_not_allowed"

    # Switching back to Auto restores browser role.
    plan_session.set_mode(AUTO)
    assert "browser" in plan_session._visible_roles().roles
