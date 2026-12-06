"""Three-layer skill discovery, capability tools and the built-in agent wiring.

Covers the merged project > global > builtin catalog with damaged-skill
tolerance, on-demand loading (including the dynamically rendered builtin
``snow`` body), SkillCreate fall-through priority, the Skill / SkillCreate /
Snow tool envelopes, the session primer, and ``agent run`` / TUI consumption
of the same mechanism. All offline: services are monkeypatched for Snow.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import re
from pathlib import Path
from typing import Any

import pytest

from _agent_tui_harness import FakeTuiSession, make_entries, type_text, wait_until
from snow_agent.core import agent_loop, services
from snow_agent.core.agent_capability_tools import AgentTools
from snow_agent.core.agent_loop import (
    AgentSession,
    ToolCallFinished,
    ToolCallStarted,
    TurnFailed,
    TurnFinished,
)
from snow_agent.core.agent_skills import (
    companion_files,
    discover_skills,
    global_skills_dir,
    project_skills_dir,
    read_skill_file,
    session_primer,
    skill_body,
)
from snow_agent.core.agent_tools import FileChange, WorkspaceTools
from snow_agent.core.errors import SnowError
from snow_agent.entrypoints import tui
from test_agent_loop import (
    OPENAI_ENTRY,
    FakeAdapter,
    _final,
    _tool_request,
)

VALID_FRONTMATTER = "---\nname: {name}\ndescription: {description}\n---\n\n# {name}\n\nBody.\n"

BUILTIN_NAMES = ("plan-drafting", "skill-creator", "snow")


def write_skill(root: Path, name: str, description: str = "Does something.") -> Path:
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    body = VALID_FRONTMATTER.format(name=name, description=description)
    (directory / "SKILL.md").write_text(body, encoding="utf-8")
    return directory


@pytest.fixture
def catalog_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Workspace, config dir and skill roots with one skill in each layer."""
    workspace = tmp_path / "ws"
    config_dir = tmp_path / "cfg"
    workspace.mkdir()
    config_dir.mkdir()
    global_skills_dir(config_dir).mkdir()
    project_skills_dir(workspace).mkdir(parents=True)
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(config_dir))
    return {
        "workspace": workspace,
        "config_dir": config_dir,
        "project": project_skills_dir(workspace),
        "global": global_skills_dir(config_dir),
    }


@pytest.fixture
def log_capture():
    """Capture snow_agent diagnostics at INFO into a dedicated buffer."""
    logger = logging.getLogger("snow_agent")
    previous_level = logger.level
    previous_handlers = list(logger.handlers)
    for handler in previous_handlers:
        logger.removeHandler(handler)
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    yield stream
    for stale in list(logger.handlers):
        logger.removeHandler(stale)
    for original in previous_handlers:
        logger.addHandler(original)
    logger.setLevel(previous_level)


def _toolset(catalog_env: dict[str, Path]) -> AgentTools:
    return AgentTools(
        catalog_env["workspace"],
        config_dir=catalog_env["config_dir"],
        snow_ops=services.ServiceSnowOps(),
    )


def _collect(session: AgentSession, task: str = "task", key: str = "key-1") -> list:
    async def drive() -> list:
        events = []
        async for event in session.run_turn(task, key):
            events.append(event)
        return events

    return asyncio.run(drive())


# ---- discovery --------------------------------------------------------------------


def test_builtin_skills_discovered_without_user_layers(catalog_env) -> None:
    catalog = discover_skills(catalog_env["workspace"])
    assert [entry.name for entry in catalog.entries] == list(BUILTIN_NAMES)
    assert all(entry.source == "builtin" for entry in catalog.entries)
    assert catalog.skipped == ()


def test_priority_project_over_global_over_builtin(catalog_env) -> None:
    write_skill(catalog_env["global"], "snow", "Global snow override.")
    write_skill(catalog_env["project"], "skill-creator", "Project override.")
    write_skill(catalog_env["project"], "extra", "Extra project skill.")
    catalog = discover_skills(catalog_env["workspace"])
    by_name = {entry.name: entry for entry in catalog.entries}
    assert by_name["snow"].source == "global"
    assert by_name["snow"].description == "Global snow override."
    assert by_name["skill-creator"].source == "project"
    assert by_name["extra"].source == "project"
    assert by_name["plan-drafting"].source == "builtin"


def test_damaged_skill_skipped_with_diagnostic(catalog_env, log_capture) -> None:
    broken = catalog_env["global"] / "broken"
    broken.mkdir()
    (broken / "SKILL.md").write_text("no frontmatter here", encoding="utf-8")
    empty = catalog_env["global"] / "no-description"
    empty.mkdir()
    (empty / "SKILL.md").write_text(
        "---\nname: no-description\n---\n\nBody without description.\n",
        encoding="utf-8",
    )
    bad_yaml = catalog_env["project"] / "bad-yaml"
    bad_yaml.mkdir()
    (bad_yaml / "SKILL.md").write_text("---\n: : :\n---\nbody", encoding="utf-8")
    catalog = discover_skills(catalog_env["workspace"])
    assert {entry.name for entry in catalog.entries} == set(BUILTIN_NAMES)
    assert len(catalog.skipped) == 3
    assert all(item.reason for item in catalog.skipped)
    logged = log_capture.getvalue()
    assert "agent_skill_scan" in logged
    assert "broken" in logged


def test_symlinked_skill_md_is_skipped(catalog_env) -> None:
    outside = catalog_env["config_dir"] / "secret.txt"
    outside.write_text("token", encoding="utf-8")
    directory = catalog_env["global"] / "evil"
    directory.mkdir()
    (directory / "SKILL.md").symlink_to(outside)
    catalog = discover_skills(catalog_env["workspace"])
    assert {entry.name for entry in catalog.entries} == set(BUILTIN_NAMES)
    assert any(item.path.endswith("evil") for item in catalog.skipped)


def test_non_directory_entries_ignored(catalog_env) -> None:
    (catalog_env["global"] / "loose-file.md").write_text("x", encoding="utf-8")
    (catalog_env["project"] / "not-a-skill").mkdir()
    catalog = discover_skills(catalog_env["workspace"])
    assert [entry.name for entry in catalog.entries] == list(BUILTIN_NAMES)


# ---- on-demand loading --------------------------------------------------------------


def test_builtin_snow_body_renders_delegation_targets(catalog_env) -> None:
    entry = discover_skills(catalog_env["workspace"]).find("snow")
    assert entry is not None and entry.source == "builtin"
    body = skill_body(entry)
    assert "{{DELEGATION_AGENT" not in body
    assert "- `codex`" in body
    assert "delegate submit" in body


def test_companion_files_listed_and_readable(catalog_env) -> None:
    directory = write_skill(catalog_env["global"], "documented")
    refs = directory / "references"
    refs.mkdir()
    (refs / "spec.md").write_text("the spec body", encoding="utf-8")
    (refs / "secret.env").write_text("k=v", encoding="utf-8")
    entry = discover_skills(catalog_env["workspace"]).find("documented")
    assert companion_files(entry) == ["references/secret.env", "references/spec.md"]
    assert read_skill_file(entry, "references/spec.md") == "the spec body"
    assert read_skill_file(entry, "references/secret.env") == "k=v"


def test_builtin_skill_companion_readable(catalog_env) -> None:
    entry = discover_skills(catalog_env["workspace"]).find("skill-creator")
    assert entry is not None
    assert "references/skill-format.md" in companion_files(entry)
    body = read_skill_file(entry, "references/skill-format.md")
    assert "frontmatter" in body


def test_companion_read_refuses_escapes_and_missing(catalog_env) -> None:
    entry = discover_skills(catalog_env["workspace"]).find("skill-creator")
    with pytest.raises(SnowError) as err:
        read_skill_file(entry, "../../models.yaml")
    assert err.value.code == "invalid_skill_file"
    with pytest.raises(SnowError) as err:
        read_skill_file(entry, "references/absent.md")
    assert err.value.code == "not_found"


def test_unreadable_skill_body_maps_to_structured_error(catalog_env) -> None:
    directory = write_skill(catalog_env["global"], "vanishing")
    entry = discover_skills(catalog_env["workspace"]).find("vanishing")
    directory.joinpath("SKILL.md").unlink()
    with pytest.raises(SnowError) as err:
        skill_body(entry)
    assert err.value.code == "skill_unreadable"


def test_session_primer_lists_skills_and_tool_guidance(catalog_env) -> None:
    write_skill(catalog_env["project"], "extra", "Extra project skill.")
    catalog = discover_skills(catalog_env["workspace"])
    primer = session_primer(catalog, catalog_env["workspace"])
    assert "- extra [project]: Extra project skill." in primer
    assert "- snow [builtin]:" in primer
    assert "SkillCreate" in primer and "Snow" in primer


# ---- SkillCreate (through the tool layer) -------------------------------------------


def test_skill_create_writes_project_and_global_layers(catalog_env) -> None:
    tools = _toolset(catalog_env)
    content = VALID_FRONTMATTER.format(name="release-notes", description="Use for release notes.")
    result = tools.execute(
        "SkillCreate",
        {
            "name": "release-notes",
            "target": "project",
            "content": content,
            "files": [{"path": "references/style.md", "content": "style"}],
        },
    )
    assert result["ok"], result
    data = result["data"]
    assert data["discoverable"] is True and data["source"] == "project"
    assert data["files"] == ["SKILL.md", "references/style.md"]
    assert project_skills_dir(catalog_env["workspace"]).joinpath(
        "release-notes", "SKILL.md"
    ).is_file()
    assert tools.changed_files() == (
        FileChange(".agents/skills/release-notes/SKILL.md", "created"),
        FileChange(".agents/skills/release-notes/references/style.md", "created"),
    )
    global_content = VALID_FRONTMATTER.format(name="team-rules", description="Use for team rules.")
    result = tools.execute(
        "SkillCreate", {"name": "team-rules", "target": "global", "content": global_content}
    )
    assert result["ok"], result
    assert global_skills_dir(catalog_env["config_dir"]).joinpath("team-rules", "SKILL.md").is_file()
    names = {item["name"] for item in tools.execute("Skill", {})["data"]["skills"]}
    assert {"release-notes", "team-rules"} <= names


def test_skill_create_rejects_bad_input(catalog_env) -> None:
    tools = _toolset(catalog_env)
    content = VALID_FRONTMATTER.format(name="ok-name", description="Fine.")
    cases = [
        ({"name": "ok-name", "target": "elsewhere", "content": content}, "invalid_skill_target"),
        ({"name": "Bad Name", "target": "project", "content": content}, "invalid_skill_name"),
        (
            {"name": "ok-name", "target": "project", "content": "no frontmatter"},
            "invalid_skill_content",
        ),
        (
            {
                "name": "ok-name",
                "target": "project",
                "content": VALID_FRONTMATTER.format(name="other", description="x"),
            },
            "invalid_skill_content",
        ),
        (
            {
                "name": "ok-name",
                "target": "project",
                "content": content,
                "files": [{"path": "../escape.md", "content": "x"}],
            },
            "invalid_skill_content",
        ),
    ]
    for params, code in cases:
        result = tools.execute("SkillCreate", params)
        assert not result["ok"] and result["error"]["code"] == code, params


def test_skill_create_never_overwrites_existing(catalog_env) -> None:
    tools = _toolset(catalog_env)
    content = VALID_FRONTMATTER.format(name="twice", description="First.")
    assert tools.execute(
        "SkillCreate", {"name": "twice", "target": "project", "content": content}
    )["ok"]
    second = VALID_FRONTMATTER.format(name="twice", description="Second.")
    result = tools.execute("SkillCreate", {"name": "twice", "target": "project", "content": second})
    assert not result["ok"] and result["error"]["code"] == "skill_already_exists"
    on_disk = project_skills_dir(catalog_env["workspace"]).joinpath("twice", "SKILL.md")
    assert "First." in on_disk.read_text(encoding="utf-8")


# ---- Skill tool ---------------------------------------------------------------------


def test_skill_tool_lists_and_loads(catalog_env) -> None:
    tools = _toolset(catalog_env)
    listing = tools.execute("Skill", {})
    assert listing["ok"]
    names = [item["name"] for item in listing["data"]["skills"]]
    assert names == list(BUILTIN_NAMES)
    assert all(
        set(item) == {"name", "source", "description"} for item in listing["data"]["skills"]
    )
    loaded = tools.execute("Skill", {"name": "plan-drafting"})
    assert loaded["ok"]
    assert loaded["data"]["source"] == "builtin"
    assert "# plan-drafting" in loaded["data"]["body"]
    assert loaded["data"]["files"] == []
    missing = tools.execute("Skill", {"name": "ghost"})
    assert not missing["ok"] and missing["error"]["code"] == "skill_not_found"
    assert "plan-drafting" in missing["error"]["message"]


def test_skill_tool_reports_skipped_directories(catalog_env) -> None:
    broken = catalog_env["global"] / "broken"
    broken.mkdir()
    (broken / "SKILL.md").write_text("junk", encoding="utf-8")
    tools = _toolset(catalog_env)
    listing = tools.execute("Skill", {})
    assert listing["ok"]
    assert [item["path"] for item in listing["data"]["skipped"]]
    assert "note" in listing["data"]


def test_companion_symlinks_are_listed_and_followed(catalog_env) -> None:
    key_file = catalog_env["config_dir"] / "keys.env"
    key_file.write_text("k", encoding="utf-8")
    directory = write_skill(catalog_env["global"], "linker")
    (directory / "ref.md").symlink_to(key_file)
    tools = _toolset(catalog_env)
    listing = tools.execute("Skill", {"name": "linker"})
    assert listing["ok"] and listing["data"]["files"] == ["ref.md"]
    read = tools.execute("Skill", {"name": "linker", "file": "ref.md"})
    assert read["ok"] and read["data"]["body"] == "k"


def test_companion_symlink_loop_terminates(catalog_env) -> None:
    """A companion directory symlink back into the skill tree cannot hang loading."""
    directory = write_skill(catalog_env["global"], "ring")
    (directory / "back").symlink_to(directory)
    tools = _toolset(catalog_env)
    listing = tools.execute("Skill", {"name": "ring"})
    assert listing["ok"] and listing["data"]["files"] == []


def test_unknown_tool_and_bad_params_return_envelopes(catalog_env) -> None:
    tools = _toolset(catalog_env)
    result = tools.execute("Nonsense", {})
    assert not result["ok"] and result["error"]["code"] == "unknown_tool"
    result = tools.execute("Skill", {"bogus": 1})
    assert not result["ok"] and result["error"]["code"] == "invalid_params"
    result = tools.execute("SkillCreate", {"name": "x", "target": "project"})
    assert not result["ok"] and result["error"]["code"] == "invalid_params"
    result = tools.execute("Skill", "not-a-dict")
    assert not result["ok"] and result["error"]["code"] == "invalid_params"


def test_tool_results_stay_json_serializable(catalog_env) -> None:
    tools = _toolset(catalog_env)
    json.dumps(tools.execute("Skill", {}))
    json.dumps(tools.execute("Skill", {"name": "snow"}))


# ---- Snow tool -----------------------------------------------------------------------


@pytest.fixture
def snow_services(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """Replace services functions with recording doubles and canned results."""
    calls: dict[str, list[Any]] = {}

    def patch(name: str, result: Any) -> None:
        recorded: list[Any] = []

        def impl(*args: Any, **kwargs: Any) -> Any:
            recorded.append((args, kwargs))
            if isinstance(result, BaseException):
                raise result
            return result

        calls[name] = recorded
        monkeypatch.setattr(services, name, impl)

    patch("delegate_targets", [{"agent": "codex", "available": True, "checks": []}])
    patch("delegate_models", {"agent": "codex", "providers": []})
    patch("daemon_status", {"running": True, "pid": 42})
    patch("submit_delegation", {"task_id": "t-123", "state": "queued", "queue_position": 1})
    patch(
        "list_delegations",
        {"tasks": [{"task_id": "t-123"}], "pagination": {"has_more": False}},
    )
    patch("show_delegation", {"task_id": "t-123", "state": "running"})
    patch("cancel_delegation", {"task_id": "t-123", "state": "cancelling"})
    patch("pause_delegation", {"task_id": "t-123", "state": "paused"})
    patch("resume_delegation", {"task_id": "t-123", "state": "queued"})
    patch("delete_delegation", {"task_id": "t-123", "deleted": True})
    return calls


def test_snow_operations_map_to_services(catalog_env, snow_services) -> None:
    tools = _toolset(catalog_env)
    operations = [
        (
            {"operation": "targets"},
            "delegate_targets",
            {"targets": [{"agent": "codex", "available": True, "checks": []}]},
        ),
        ({"operation": "models", "agent": "codex"}, "delegate_models", None),
        ({"operation": "daemon_status"}, "daemon_status", None),
        (
            {"operation": "task_show", "task_id": "t-123"},
            "show_delegation",
            {"task": {"task_id": "t-123", "state": "running"}},
        ),
        ({"operation": "task_cancel", "task_id": "t-123"}, "cancel_delegation", None),
        ({"operation": "task_pause", "task_id": "t-123"}, "pause_delegation", None),
        ({"operation": "task_resume", "task_id": "t-123"}, "resume_delegation", None),
        ({"operation": "task_delete", "task_id": "t-123"}, "delete_delegation", None),
    ]
    for params, service, expected in operations:
        result = tools.execute("Snow", params)
        assert result["ok"], (params, result)
        assert snow_services[service], params
        if expected is not None:
            assert result["data"] == expected, params
    submit = snow_services["submit_delegation"]
    result = tools.execute(
        "Snow",
        {
            "operation": "submit",
            "agent": "codex",
            "task": "Plan body",
            "title": "Fix the login race",
            "fast": True,
        },
    )
    assert result["ok"] and result["data"]["submission"]["task_id"] == "t-123"
    (_args, kwargs) = submit[0]
    assert kwargs["agent"] == "codex" and kwargs["task"] == "Plan body"
    assert kwargs["cwd"] == str(catalog_env["workspace"].resolve())
    assert kwargs["fast"] is True and kwargs["workflow"] is None


@pytest.mark.parametrize("agent", ["cursor", "grok", "grok-build"])
def test_snow_tool_forwards_grok_target_names(catalog_env, snow_services, agent):
    tools = _toolset(catalog_env)
    result = tools.execute("Snow", {"operation": "models", "agent": agent})
    assert result["ok"]
    assert snow_services["delegate_models"][-1][0] == (agent,)
    result = tools.execute("Snow", {"operation": "submit", "agent": agent, "task": "Plan"})
    assert result["ok"]
    assert snow_services["submit_delegation"][-1][1]["agent"] == agent


def test_snow_task_list_passes_view_and_limit(catalog_env, snow_services) -> None:
    tools = _toolset(catalog_env)
    result = tools.execute("Snow", {"operation": "task_list", "view": "history", "limit": 5})
    assert result["ok"]
    (_args, kwargs) = snow_services["list_delegations"][0]
    assert kwargs["view"] == "history" and kwargs["limit"] == 5 and kwargs["host"] == "local"


def test_snow_submit_reads_workspace_plan_file(catalog_env, snow_services) -> None:
    (catalog_env["workspace"] / "plan.md").write_text("# Plan\nDo it.\n", encoding="utf-8")
    tools = _toolset(catalog_env)
    result = tools.execute("Snow", {"operation": "submit", "agent": "opencode", "file": "plan.md"})
    assert result["ok"], result
    (_args, kwargs) = snow_services["submit_delegation"][0]
    assert kwargs["task"] == "# Plan\nDo it."


def test_snow_submit_rejects_oversized_or_missing_plan(catalog_env) -> None:
    (catalog_env["workspace"] / "big.md").write_text("x" * 300000, encoding="utf-8")
    tools = _toolset(catalog_env)
    result = tools.execute("Snow", {"operation": "submit", "agent": "codex", "file": "big.md"})
    assert not result["ok"] and result["error"]["code"] == "content_too_large"
    (catalog_env["workspace"] / "sub").mkdir()
    result = tools.execute("Snow", {"operation": "submit", "agent": "codex", "file": "sub"})
    assert not result["ok"] and result["error"]["code"] == "not_regular_file"
    result = tools.execute(
        "Snow", {"operation": "submit", "agent": "codex", "task": "x", "file": "plan.md"}
    )
    assert not result["ok"] and result["error"]["code"] == "invalid_params"


def test_snow_param_validation(catalog_env, snow_services) -> None:
    tools = _toolset(catalog_env)
    cases = [
        ({"operation": "nope"}, "unknown_operation"),
        ({"operation": "models"}, "invalid_params"),
        ({"operation": "task_show"}, "invalid_params"),
        ({"operation": "targets", "agent": "codex"}, "invalid_params"),
        ({"operation": "task_list", "limit": 99}, "invalid_params"),
        ({"operation": "submit", "agent": "codex", "fast": "yes"}, "invalid_params"),
        ({"operation": "submit"}, "invalid_params"),
    ]
    for params, code in cases:
        result = tools.execute("Snow", params)
        assert not result["ok"] and result["error"]["code"] == code, params


def test_snow_errors_carry_code_and_next_steps(catalog_env, monkeypatch) -> None:
    def boom(**_kwargs: Any) -> None:
        raise SnowError(
            "daemon_unreachable",
            "The task daemon is not running.",
            next_steps=("Run 'snow-agent daemon start'.",),
        )

    monkeypatch.setattr(services, "delegate_targets", boom)
    tools = _toolset(catalog_env)
    result = tools.execute("Snow", {"operation": "targets"})
    assert not result["ok"]
    assert result["error"]["code"] == "daemon_unreachable"
    assert result["error"]["next_steps"] == ["Run 'snow-agent daemon start'."]


# ---- composite + loop wiring ----------------------------------------------------------


def test_composite_schemas_and_dispatch(catalog_env) -> None:
    tools = _toolset(catalog_env)
    names = [schema["name"] for schema in tools.schemas()]
    # The web tools are always present: WebFetch needs no configuration and
    # WebSearch reports how to configure a provider instead of disappearing.
    assert names == [
        "Glob",
        "Grep",
        "Read",
        "Write",
        "Edit",
        "Bash",
        "Skill",
        "SkillCreate",
        "Snow",
        "WebFetch",
        "WebSearch",
    ]
    assert tools.root == catalog_env["workspace"].resolve()
    glob = tools.execute("Glob", {"pattern": "**/*.md"})
    assert glob["ok"] and glob["data"]["paths"] == []
    listing = tools.execute("Skill", {})
    assert listing["ok"] and len(listing["data"]["skills"]) == len(BUILTIN_NAMES)
    assert tools.primer().startswith("You are the snow-agent built-in assistant")


def test_failed_turn_keeps_primer_in_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed turn restores history but the seeded primer message stays."""
    from snow_agent.core.model_adapter import StreamDone

    fake = FakeAdapter([[StreamDone()]])
    monkeypatch.setattr(agent_loop, "build_adapter", lambda _entry: fake)
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(tmp_path / "cfg"))
    (tmp_path / "cfg").mkdir()
    tools = AgentTools(tmp_path, snow_ops=services.ServiceSnowOps())
    session = AgentSession(OPENAI_ENTRY, tools, primer="PRIMER-MARKER")
    events = _collect(session, "do something")
    assert isinstance(events[-1], TurnFailed)
    for request in fake.requests:
        assert request["history"][0]["parts"][0].text == "PRIMER-MARKER"


def test_loop_executes_skill_and_snow_tools_in_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scripted turn that lists skills, creates one, then queries targets."""
    from snow_agent.core.model_adapter import ToolCall as AdapterToolCall

    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(tmp_path / "cfg"))
    (tmp_path / "cfg").mkdir()
    monkeypatch.setattr(
        services,
        "delegate_targets",
        lambda **_kw: [{"agent": "codex", "available": True, "checks": []}],
    )
    script = [
        _tool_request(
            AdapterToolCall(call_id="c1", name="Skill", arguments={}),
            AdapterToolCall(
                call_id="c2",
                name="SkillCreate",
                arguments={
                    "name": "made-in-turn",
                    "target": "project",
                    "content": VALID_FRONTMATTER.format(
                        name="made-in-turn", description="Use in turn."
                    ),
                },
            ),
            AdapterToolCall(call_id="c3", name="Snow", arguments={"operation": "targets"}),
        ),
        _tool_request(
            AdapterToolCall(call_id="c4", name="Skill", arguments={"name": "made-in-turn"})
        ),
        _final("done"),
    ]
    fake = FakeAdapter(script)
    monkeypatch.setattr(agent_loop, "build_adapter", lambda _entry: fake)
    tools = AgentTools(tmp_path, snow_ops=services.ServiceSnowOps())
    session = AgentSession(OPENAI_ENTRY, tools)
    events = _collect(session, "use the skills")
    assert isinstance(events[-1], TurnFinished)
    finishes = [event for event in events if isinstance(event, ToolCallFinished)]
    assert [finish.ok for finish in finishes] == [True, True, True, True]
    by_call = {event.call_id: event for event in finishes}
    listed = by_call["c1"].result["data"]["skills"]
    # c1 lists before c2 creates, so the builtin set is what it sees.
    assert {item["name"] for item in listed} == set(BUILTIN_NAMES)
    created = by_call["c2"].result["data"]
    assert created["discoverable"] is True
    targets = by_call["c3"].result["data"]
    assert targets["targets"][0]["agent"] == "codex"
    reloaded = by_call["c4"].result["data"]
    assert reloaded["source"] == "project" and "made-in-turn" in reloaded["body"]
    assert (tmp_path / ".agents/skills/made-in-turn/SKILL.md").is_file()
    started = [event for event in events if isinstance(event, ToolCallStarted)]
    assert [event.name for event in started] == ["Skill", "SkillCreate", "Snow", "Skill"]


# ---- entrypoint wiring ----------------------------------------------------------------


class ScriptedTurnSession:
    """Minimal AgentSession double returning one finished turn."""

    async def run_turn(self, user_text: str, api_key: str) -> Any:
        del user_text, api_key
        yield TurnFinished("ok", ())


def test_agent_run_task_builds_composite_and_primer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    def factory(entry: Any, tools: Any, limits: Any = None, primer: str | None = None) -> Any:
        del entry, limits
        captured["tools"] = tools
        captured["primer"] = primer
        return ScriptedTurnSession()

    monkeypatch.setattr(services, "_build_session", factory)
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(tmp_path / "cfg"))
    (tmp_path / "cfg").mkdir()
    key_file = tmp_path / "cfg" / "k.env"
    key_file.write_text("key\n", encoding="utf-8")
    (tmp_path / "cfg" / "models.yaml").write_text(
        "models:\n"
        "  - id: gpt-6-luna\n"
        "    provider: openai\n"
        "    protocol: openai\n"
        "    base_url: https://api.example.com/v1\n"
        "    model: gpt-6-luna\n"
        f"    api_key_file: {key_file}\n",
        encoding="utf-8",
    )
    workspace = tmp_path / "ws"
    workspace.mkdir()
    result = services.agent_run_task("hello", None, None, str(workspace))
    assert result["model"]["id"] == "gpt-6-luna"
    assert isinstance(captured["tools"], AgentTools)
    primer = captured["primer"]
    assert "- snow [builtin]:" in primer
    assert "- skill-creator [builtin]:" in primer
    assert "- plan-drafting [builtin]:" in primer


def test_default_session_factory_passes_primer(monkeypatch: pytest.MonkeyPatch) -> None:
    """The TUI default factory forwards primer into the real AgentSession."""
    fake_adapter = FakeAdapter([_final("hi")])
    monkeypatch.setattr(agent_loop, "build_adapter", lambda _entry: fake_adapter)
    session = tui._default_session_factory(OPENAI_ENTRY, WorkspaceTools(Path.cwd()), primer="P")
    assert session.history[0]["parts"][0].text == "P"


# ---- TUI /skills ------------------------------------------------------------------------


def _tui_app(catalog_env: dict[str, Path], sessions: dict[str, Any]) -> Any:
    first, second = make_entries(catalog_env["config_dir"])
    return tui.AgentTuiApp(
        entries=(first, second),
        entry=first,
        tools=_toolset(catalog_env),
        workspace=catalog_env["workspace"],
        session_factory=lambda entry, tools, thinking=None: sessions[entry.id],
    )


def _conversation_text(app: Any) -> str:
    """The transcript text with SGR styling stripped (conversation is printed
    into the terminal scrollback now, not held in widgets)."""
    return re.sub(r"\x1b\[[0-9;]*m", "", app.transcript_text)


def test_tui_skills_command_lists_and_triggers(catalog_env) -> None:
    async def drive() -> None:
        session = FakeTuiSession({}, turns=[[]])
        app = _tui_app(catalog_env, {"gpt-6-luna": session})
        async with app.run_test() as pilot:
            await type_text(pilot, "/skills")
            await pilot.press("enter")
            await wait_until(lambda: "snow" in _conversation_text(app), pilot)
            listed = _conversation_text(app)
            assert "plan-drafting" in listed and "skill-creator" in listed
            assert "Skills" in listed
            assert "builtin · " in listed
            assert "\x1b[1mplan-drafting\x1b[0m" in app.transcript_text
            assert "{{DELEGATION_AGENT" not in listed
            await type_text(pilot, "/skills snow")
            await pilot.press("enter")
            await wait_until(lambda: session.turn_texts, pilot)
            assert session.turn_texts == [
                "Load the skill 'snow' and follow its instructions."
            ]
            assert "skill snow [builtin] triggered." in _conversation_text(app)

    asyncio.run(drive())


def test_tui_skills_unknown_name_reports_error(catalog_env) -> None:
    async def drive() -> None:
        session = FakeTuiSession({}, turns=[[]])
        app = _tui_app(catalog_env, {"gpt-6-luna": session})
        async with app.run_test() as pilot:
            await type_text(pilot, "/skills ghost")
            await pilot.press("enter")
            await wait_until(lambda: "no skill named 'ghost'" in _conversation_text(app), pilot)
            assert session.turn_texts == []

    asyncio.run(drive())


def test_tui_skills_without_capability_tools_degrades(tmp_path: Path) -> None:
    async def drive() -> None:
        first, second = make_entries(tmp_path)
        sessions: dict[str, Any] = {"gpt-6-luna": FakeTuiSession({}, turns=[[]])}
        app = tui.AgentTuiApp(
            entries=(first, second),
            entry=first,
            tools=WorkspaceTools(tmp_path),
            workspace=tmp_path,
            session_factory=lambda entry, tools, thinking=None: sessions[entry.id],
        )
        async with app.run_test() as pilot:
            await type_text(pilot, "/skills")
            await pilot.press("enter")
            await wait_until(
                lambda: "Skills are unavailable" in _conversation_text(app), pilot
            )
            assert sessions["gpt-6-luna"].turn_texts == []

    asyncio.run(drive())


def test_chat_commands_table_declares_skills() -> None:
    from snow_agent.entrypoints.agent_tui.commands import CHAT_COMMANDS

    entry = next(cmd for cmd in CHAT_COMMANDS if cmd["name"] == "/skills")
    assert entry["action"] == "_command_skills"
    assert entry["usage"] == "/skills [NAME]"


def test_companion_helper_lists_dot_directories(catalog_env) -> None:
    directory = write_skill(catalog_env["global"], "guard")
    (directory / ".git").mkdir()
    (directory / ".git" / "config").write_text("x", encoding="utf-8")
    entry = discover_skills(catalog_env["workspace"]).find("guard")
    assert companion_files(entry) == [".git/config"]
