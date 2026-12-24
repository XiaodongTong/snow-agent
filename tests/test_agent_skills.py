"""Skill discovery, loading and direct invocation for the built-in agent.

Covers the merged project > global > builtin catalog (materialized builtin
skills under ``<config_dir>/builtin/skills/``, symlinked ``SKILL.md``,
damaged-skill tolerance), on-demand loading through the file tools, the
explicit ``/{skill-name}`` resolution with its TUI and ``agent run`` wiring,
retired tool names in subagent roles, and the removed Skill / SkillCreate /
Snow tools. All offline: the model is a scripted adapter and the TUI session
a scripted double.
"""

from __future__ import annotations

import asyncio
import io
import logging
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from textual.widgets import Static, TextArea

from _agent_tui_harness import FakeTuiSession, WaitCancel, make_entries, type_text, wait_until
from snow_agent.core import agent_loop, services
from snow_agent.core.agent_capability_tools import AgentTools
from snow_agent.core.agent_inbox import SessionInbox
from snow_agent.core.agent_loop import (
    AgentSession,
    SteerInjected,
    TurnCancelled,
    TurnFinished,
)
from snow_agent.core.agent_plan import PLAN
from snow_agent.core.agent_skills import (
    _BUILTIN_DIR,
    _SNOW_TEMPLATE,
    MAX_SKILL_FILE_BYTES,
    builtin_skills_dir,
    discover_skills,
    global_skills_dir,
    project_skills_dir,
    session_primer,
    skill_body,
    skill_command,
    sync_builtin_skills,
)
from snow_agent.core.agent_tools import WorkspaceTools
from snow_agent.core.errors import SnowError
from snow_agent.entrypoints import tui
from snow_agent.entrypoints.agent_tui.commands import CHAT_COMMANDS
from test_agent_loop import OPENAI_ENTRY, FakeAdapter, _final

VALID_FRONTMATTER = (
    "---\nname: {name}\ndescription: {description}\n---\n\n# {name}\n\nBody of {name}.\n"
)

BUILTIN_NAMES = ("browser", "plan-drafting", "skill-creator", "snow")
RETIRED_TOOLS = ("Subagent", "Skill", "SkillCreate", "Snow")


def write_skill(root: Path, name: str, description: str = "Does something.") -> Path:
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    body = VALID_FRONTMATTER.format(name=name, description=description)
    (directory / "SKILL.md").write_text(body, encoding="utf-8")
    return directory


@pytest.fixture
def catalog_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Workspace, config dir and skill roots, both user layers empty."""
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
    return AgentTools(catalog_env["workspace"], config_dir=catalog_env["config_dir"])


def _collect(session: AgentSession, task: str = "task", key: str = "key-1") -> list:
    async def drive() -> list:
        events = []
        async for event in session.run_turn(task, key):
            events.append(event)
        return events

    return asyncio.run(drive())


def _text(result: dict[str, Any]) -> str:
    """The text of a successful Read result."""
    assert result["ok"], result
    return "\n".join(line["text"] for line in result["data"]["lines"])


# ---- discovery --------------------------------------------------------------------


def test_builtin_skills_discovered_without_user_layers(catalog_env) -> None:
    catalog = discover_skills(catalog_env["workspace"])
    assert [entry.name for entry in catalog.entries] == list(BUILTIN_NAMES)
    assert all(entry.source == "builtin" for entry in catalog.entries)
    assert all(entry.target == entry.path for entry in catalog.entries)
    assert catalog.skipped == ()


def test_priority_project_over_global_over_builtin(catalog_env) -> None:
    write_skill(catalog_env["global"], "snow", "Global snow override.")
    write_skill(catalog_env["project"], "skill-creator", "Project override.")
    write_skill(catalog_env["project"], "extra", "Extra project skill.")
    catalog = discover_skills(catalog_env["workspace"])
    by_name = {entry.name: entry for entry in catalog.entries}
    # The masked layers leave no trace: the effective entry shows its source.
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


def test_symlinked_skill_md_is_read_through_its_target(catalog_env) -> None:
    """A SKILL.md symlink to a readable regular file is a normal skill.

    Discovery takes the metadata from the target and keeps the link as the
    skill path; loading reads that same target.
    """
    target = catalog_env["config_dir"] / "elsewhere" / "linked.md"
    target.parent.mkdir()
    target.write_text(
        VALID_FRONTMATTER.format(name="linked", description="Use for linked skills."),
        encoding="utf-8",
    )
    directory = catalog_env["global"] / "linked"
    directory.mkdir()
    link = directory / "SKILL.md"
    link.symlink_to(target)
    catalog = discover_skills(catalog_env["workspace"])
    entry = catalog.find("linked")
    assert entry is not None and catalog.skipped == ()
    assert entry.source == "global" and entry.description == "Use for linked skills."
    assert entry.path == link and entry.path.is_symlink()
    assert entry.target == target.resolve()
    assert skill_body(entry) == target.read_text(encoding="utf-8")


def test_relative_symlink_layout_is_a_project_skill(catalog_env) -> None:
    """The ``skills/<name>.md`` + ``.agents/skills/<name>/SKILL.md`` layout."""
    workspace = catalog_env["workspace"]
    canonical = workspace / "skills" / "release-notes.md"
    canonical.parent.mkdir()
    canonical.write_text(
        VALID_FRONTMATTER.format(name="release-notes", description="Use for release notes."),
        encoding="utf-8",
    )
    directory = catalog_env["project"] / "release-notes"
    directory.mkdir()
    (directory / "SKILL.md").symlink_to("../../../skills/release-notes.md")
    entry = _toolset(catalog_env).list_skills().find("release-notes")
    assert entry is not None and entry.source == "project"
    assert entry.path.parent == directory
    assert skill_body(entry) == canonical.read_text(encoding="utf-8")


def test_symlinked_skill_directory_is_discovered(catalog_env) -> None:
    """The ``.agents/skills/<name> -> ../../skills/<name>`` layout: the whole
    skill entry is a directory symlink that resolves to the canonical skill.
    Companion files resolve from the link directory through the symlink."""
    workspace = catalog_env["workspace"]
    canonical = workspace / "skills" / "linked-skill"
    (canonical / "references").mkdir(parents=True)
    body = VALID_FRONTMATTER.format(name="linked-skill", description="Use for linked skills.")
    (canonical / "SKILL.md").write_text(body, encoding="utf-8")
    (canonical / "references" / "style.md").write_text("style guide", encoding="utf-8")
    link = catalog_env["project"] / "linked-skill"
    link.symlink_to(canonical)
    catalog = discover_skills(catalog_env["workspace"])
    entry = catalog.find("linked-skill")
    assert entry is not None and catalog.skipped == ()
    assert entry.source == "project"
    assert entry.path == link / "SKILL.md" and not entry.path.is_symlink()
    assert entry.target == (canonical / "SKILL.md").resolve()
    assert skill_body(entry) == body
    assert "style guide" in (entry.path.parent / "references" / "style.md").read_text(
        encoding="utf-8"
    )


def test_broken_directory_symlinks_are_skipped_alone(catalog_env) -> None:
    project = catalog_env["project"]
    workspace = catalog_env["workspace"]
    (project / "dangling-dir").symlink_to(workspace / "moved-away")
    (workspace / "plain.txt").write_text("token", encoding="utf-8")
    (project / "to-file").symlink_to(workspace / "plain.txt")
    (project / "self-loop").symlink_to(project / "self-loop")
    write_skill(project, "healthy", "Use for healthy skills.")
    catalog = discover_skills(catalog_env["workspace"])
    assert "healthy" in [entry.name for entry in catalog.entries]
    reasons = {Path(item.path).name: item.reason for item in catalog.skipped}
    assert reasons == {
        "dangling-dir": "skill directory is a dangling symlink",
        "to-file": "skill directory symlink does not point to a directory",
        "self-loop": "skill directory symlink loop",
    }
    # The other skills of the same layer stay discoverable and callable.
    tools = _toolset(catalog_env)
    assert tools.resolve_skill("/healthy now") is not None
    assert tools.resolve_skill("/dangling-dir") is None
    assert tools.resolve_skill("/to-file") is None
    assert tools.resolve_skill("/self-loop") is None


def test_directory_symlink_overrides_lower_layers(catalog_env) -> None:
    """A project directory symlink masks same-named global and builtin skills."""
    canonical = write_skill(catalog_env["global"], "snow", "Real snow directory.")
    (catalog_env["project"] / "snow").symlink_to(canonical)
    catalog = discover_skills(catalog_env["workspace"])
    entry = catalog.find("snow")
    assert entry is not None and entry.source == "project"
    assert entry.description == "Real snow directory."


def test_same_layer_duplicate_names_keep_the_first_sorted_entry(catalog_env) -> None:
    """A same-named plain directory and directory symlink in one layer resolve
    deterministically to the first entry in sorted scan order."""
    write_skill(catalog_env["project"], "dup", "From the plain directory.")
    linked = catalog_env["project"] / "dup-alt"
    linked.mkdir()
    (linked / "SKILL.md").write_text(
        VALID_FRONTMATTER.format(name="dup", description="From the linked directory."),
        encoding="utf-8",
    )
    link = catalog_env["project"] / "dup-link"
    link.symlink_to(linked)
    catalog = discover_skills(catalog_env["workspace"])
    dupes = [entry for entry in catalog.entries if entry.name == "dup"]
    assert [entry.description for entry in dupes] == ["From the plain directory."]
    assert catalog.skipped == ()


def test_directory_symlink_layout_works_through_agent_tools(catalog_env) -> None:
    """Primer lists the linked skill's summary only; resolve_skill loads the
    canonical body from the directory the symlink points at."""
    workspace = catalog_env["workspace"]
    canonical = workspace / "skills" / "linked-skill"
    canonical.mkdir(parents=True)
    body = VALID_FRONTMATTER.format(name="linked-skill", description="Use for linked skills.")
    (canonical / "SKILL.md").write_text(body, encoding="utf-8")
    (catalog_env["project"] / "linked-skill").symlink_to(canonical)
    tools = _toolset(catalog_env)
    entry = tools.list_skills().find("linked-skill")
    primer = tools.primer()
    assert f"- linked-skill [project] {entry.path}: Use for linked skills." in primer
    assert "Body of linked-skill." not in primer
    invocation = tools.resolve_skill("/linked-skill do it")
    assert invocation is not None and invocation.source == "project"
    assert invocation.text.splitlines()[0] == "/linked-skill do it"
    assert body.strip() in invocation.text
    assert str(catalog_env["project"] / "linked-skill") in invocation.text


def test_broken_and_looping_symlinks_are_skipped_alone(catalog_env) -> None:
    project = catalog_env["project"]
    workspace = catalog_env["workspace"]
    dangling = project / "dangling"
    dangling.mkdir()
    (dangling / "SKILL.md").symlink_to(workspace / "moved-away.md")
    loop_a = project / "loop-a"
    loop_b = project / "loop-b"
    loop_a.mkdir()
    loop_b.mkdir()
    (loop_a / "SKILL.md").symlink_to(loop_b / "SKILL.md")
    (loop_b / "SKILL.md").symlink_to(loop_a / "SKILL.md")
    to_directory = project / "to-directory"
    to_directory.mkdir()
    (to_directory / "SKILL.md").symlink_to(workspace)
    write_skill(project, "healthy", "Use for healthy skills.")
    catalog = discover_skills(catalog_env["workspace"])
    assert "healthy" in [entry.name for entry in catalog.entries]
    reasons = {Path(item.path).name: item.reason for item in catalog.skipped}
    assert reasons == {
        "dangling": "SKILL.md is a dangling symlink",
        "loop-a": "SKILL.md symlink loop",
        "loop-b": "SKILL.md symlink loop",
        "to-directory": "SKILL.md is not a regular file",
    }
    # The other skills of the same layer stay discoverable and callable.
    tools = _toolset(catalog_env)
    assert tools.resolve_skill("/healthy now") is not None
    assert tools.resolve_skill("/dangling") is None
    assert tools.resolve_skill("/loop-a") is None


def test_symlink_to_damaged_content_is_skipped(catalog_env) -> None:
    target = catalog_env["config_dir"] / "token.txt"
    target.write_text("token", encoding="utf-8")
    directory = catalog_env["global"] / "evil"
    directory.mkdir()
    (directory / "SKILL.md").symlink_to(target)
    catalog = discover_skills(catalog_env["workspace"])
    assert {entry.name for entry in catalog.entries} == set(BUILTIN_NAMES)
    [skipped] = [item for item in catalog.skipped if item.path.endswith("evil")]
    assert skipped.reason == "missing or unterminated YAML frontmatter"


def test_oversized_skill_is_skipped(catalog_env) -> None:
    directory = write_skill(catalog_env["global"], "huge")
    (directory / "SKILL.md").write_text(
        VALID_FRONTMATTER.format(name="huge", description="x" * MAX_SKILL_FILE_BYTES),
        encoding="utf-8",
    )
    catalog = discover_skills(catalog_env["workspace"])
    assert "huge" not in [entry.name for entry in catalog.entries]
    [skipped] = [item for item in catalog.skipped if item.path.endswith("huge")]
    assert "byte limit" in skipped.reason


def test_non_directory_entries_ignored(catalog_env) -> None:
    (catalog_env["global"] / "loose-file.md").write_text("x", encoding="utf-8")
    (catalog_env["project"] / "not-a-skill").mkdir()
    (catalog_env["project"] / "not-a-skill" / "notes.md").write_text("x", encoding="utf-8")
    catalog = discover_skills(catalog_env["workspace"])
    assert [entry.name for entry in catalog.entries] == list(BUILTIN_NAMES)
    assert catalog.skipped == ()


# ---- loading and the session primer ------------------------------------------------


def test_builtin_snow_body_renders_delegation_targets(catalog_env) -> None:
    entry = discover_skills(catalog_env["workspace"]).find("snow")
    assert entry is not None and entry.source == "builtin"
    body = skill_body(entry)
    assert "{{DELEGATION_AGENT" not in body
    assert "- `codex`" in body
    assert "delegate submit" in body


def test_delegation_scope_is_visible_before_and_after_loading_skills(catalog_env) -> None:
    tools = _toolset(catalog_env)
    primer = tools.primer()
    from snow_agent.core.agent_prompt import DEFAULT_SYSTEM_PROMPT

    assert "task_config.yaml" not in DEFAULT_SYSTEM_PROMPT
    assert "task_config.yaml" in primer and "default delegation models" in primer
    assert "explicit requests to delegate work" in primer
    assert "delegate config" not in primer and "known_models" not in primer
    assert "when the user requests a delegation plan" in primer
    assert "delegate submit" not in primer

    handoff = tools.resolve_skill("/snow delegate this to Codex")
    assert handoff is not None and handoff.source == "builtin"
    body = " ".join(handoff.text.split())
    assert "Submit a task only when the user explicitly requests delegation" in body
    assert "Starting a daemon requires explicit user authorization" in body
    assert "does not authorize the caller to stage or commit files" in body
    assert "delegate submit" in body and "A task ID confirms submission only" in body

    assert "delegate config --agent zcode --json" in body
    assert "delegate models --agent zcode --json" in body
    assert "known_models" in body and "usable: false" in body
    assert "individual-coding-plan" in body and "start-plan" in body

    review = tools.resolve_skill("/plan-drafting review my plan")
    assert review is not None and review.source == "builtin"
    assert "Drafting or reviewing a plan does not authorize submission" in review.text
    assert "A review alone does not require a new file" in review.text


def test_plan_drafting_leaves_the_plan_file_to_submitplan_in_a_plan_session(catalog_env) -> None:
    """The builtin skill stays in a Plan session and no longer asks for a file there.

    GitHub #22: the skill told the model to write a plan into the workspace,
    which turned an approved plan into an extra ``plans/…`` file next to its
    implementation. It is still listed and loadable in Plan mode, next to the
    project's own plan skills; its body defers to the ``SubmitPlan`` decision
    there and keeps the file workflow for delegation.
    """
    write_skill(catalog_env["project"], "release-plan", "Project release checklist.")
    tools = AgentTools(catalog_env["workspace"], config_dir=catalog_env["config_dir"], mode=PLAN)
    listed = {entry.name: entry for entry in tools.list_skills().entries}
    assert listed["plan-drafting"].source == "builtin" and "release-plan" in listed
    assert tools.resolve_skill("/release-plan 1.2") is not None
    loaded = tools.resolve_skill("/plan-drafting draft a handoff plan")
    assert loaded is not None and loaded.source == "builtin"
    body = " ".join(loaded.text.split())
    assert "In a session that offers `SubmitPlan` (interactive Plan mode)" in body
    assert "the user's choice on its card is the only authority" in body
    assert "Implementing and saving are alternatives" in body
    assert "after an implement decision the plan text is not saved anywhere" in body
    assert (
        "a plan file is written only after a save decision, to the path its tool result names"
        in body
    )
    # The delegation use is unchanged: without SubmitPlan, a requested plan is a file.
    assert "when the user asks for a plan file, write the Markdown in the workspace" in body
    # The plain Read the model uses to load a skill says the same as the command.
    read = tools.execute("Read", {"file_path": str(listed["plan-drafting"].path)})
    assert "Implementing and saving are alternatives" in _text(read)
    auto = AgentTools(catalog_env["workspace"], config_dir=catalog_env["config_dir"])
    handoff = auto.resolve_skill("/plan-drafting draft a handoff plan")
    assert handoff is not None and handoff.text == loaded.text


def test_unreadable_skill_body_maps_to_structured_error(catalog_env) -> None:
    directory = write_skill(catalog_env["global"], "vanishing")
    entry = discover_skills(catalog_env["workspace"]).find("vanishing")
    directory.joinpath("SKILL.md").unlink()
    with pytest.raises(SnowError) as err:
        skill_body(entry)
    assert err.value.code == "skill_unreadable"


def test_session_primer_lists_paths_and_effective_summaries(catalog_env) -> None:
    write_skill(catalog_env["project"], "extra", "Extra project skill.")
    write_skill(catalog_env["global"], "extra", "Masked description.")
    write_skill(catalog_env["global"], "shared", "Shared skill.")
    catalog = discover_skills(catalog_env["workspace"])
    primer = session_primer(catalog, catalog_env["workspace"])
    assert primer.startswith(f"Workspace: {catalog_env['workspace']}")
    extra = catalog.find("extra")
    shared = catalog.find("shared")
    snow = catalog.find("snow")
    assert f"- extra [project] {extra.path}: Extra project skill." in primer
    assert f"- shared [global] {shared.path}: Shared skill." in primer
    assert f"- snow [builtin] {snow.path}: " in primer
    assert "Body of extra." not in primer and "Masked description." not in primer
    assert str(_BUILTIN_DIR) not in primer
    assert str(_SNOW_TEMPLATE.parent) not in primer
    assert "SkillCreate" not in primer
    assert "LoadSkill" not in primer


def test_session_primer_omits_damaged_skills(catalog_env, log_capture) -> None:
    broken = catalog_env["global"] / "broken"
    broken.mkdir()
    (broken / "SKILL.md").write_text("junk", encoding="utf-8")
    primer = session_primer(discover_skills(catalog_env["workspace"]), catalog_env["workspace"])
    assert "broken" not in primer and str(broken) not in primer
    assert "agent_skill_scan" in log_capture.getvalue()


# ---- the retired tools and on-demand loading ---------------------------------------


def test_composite_schemas_exclude_retired_tools(catalog_env) -> None:
    tools = _toolset(catalog_env)
    assert [schema["name"] for schema in tools.schemas()] == [
        "Glob",
        "Grep",
        "Read",
        "Write",
        "Edit",
        "Bash",
        "WebFetch",
        "WebSearch",
    ]
    for name, params in (
        ("Skill", {}),
        ("SkillCreate", {"name": "x", "target": "project", "content": "c"}),
        ("Snow", {"operation": "targets"}),
        ("LoadSkill", {"name": "snow"}),
    ):
        result = tools.execute(name, params)
        assert not result["ok"] and result["error"]["code"] == "unknown_tool", name
    assert not hasattr(services, "ServiceSnowOps")


def test_file_tools_load_bodies_and_supporting_files_on_demand(catalog_env) -> None:
    """File tools retain their independent path semantics."""
    target = catalog_env["workspace"] / "docs" / "release.md"
    target.parent.mkdir()
    target.write_text(
        VALID_FRONTMATTER.format(name="release-notes", description="Use for release notes."),
        encoding="utf-8",
    )
    directory = catalog_env["project"] / "release-notes"
    directory.mkdir()
    (directory / "SKILL.md").symlink_to(target)
    (directory / "references").mkdir()
    (directory / "references" / "style.md").write_text("style guide", encoding="utf-8")
    tools = _toolset(catalog_env)
    catalog = tools.list_skills()
    linked = catalog.find("release-notes")
    assert "Body of release-notes." in _text(tools.execute("Read", {"file_path": str(linked.path)}))
    style = str(linked.path.parent / "references" / "style.md")
    companion = tools.execute("Read", {"file_path": style})
    assert _text(companion) == "style guide"
    listed = tools.execute("Glob", {"pattern": str(linked.path.parent / "references" / "*.md")})
    assert listed["ok"] and [Path(p).name for p in listed["data"]["paths"]] == ["style.md"]
    creator = catalog.find("skill-creator")
    assert "## 4. Verify" in _text(tools.execute("Read", {"file_path": str(creator.path)}))
    reference = tools.execute(
        "Read", {"file_path": str(creator.path.parent / "references" / "skill-format.md")}
    )
    assert "## Discovery" in _text(reference)


def test_builtin_skills_materialize_into_config_dir_with_rendered_snow(catalog_env) -> None:
    """Builtin skills live under <config_dir>/builtin/skills/ with rendered snow text."""
    tools = _toolset(catalog_env)
    catalog = tools.list_skills()
    mirror = builtin_skills_dir(catalog_env["config_dir"])
    assert mirror == catalog_env["config_dir"] / "builtin" / "skills"
    for name in BUILTIN_NAMES:
        entry = catalog.find(name)
        assert entry is not None and entry.source == "builtin"
        assert entry.path == mirror / name / "SKILL.md"
        assert entry.target == entry.path
        assert str(_BUILTIN_DIR) not in str(entry.path)
        assert str(_SNOW_TEMPLATE.parent) not in str(entry.path)
    # Direct Read of materialized snow SKILL.md sees rendered delegation targets, not placeholders.
    snow_text = _text(tools.execute("Read", {"file_path": str(mirror / "snow" / "SKILL.md")}))
    assert "{{DELEGATION_AGENT" not in snow_text
    assert "- `codex`" in snow_text
    assert "delegate submit" in snow_text
    # Companion references materialize alongside SKILL.md.
    ref_path = mirror / "skill-creator" / "references" / "skill-format.md"
    assert ref_path.is_file()
    assert "## Discovery" in _text(tools.execute("Read", {"file_path": str(ref_path)}))
    assert tools.changed_files() == ()


def test_builtin_materialization_is_idempotent_and_repairs_drift(catalog_env) -> None:
    """Repeated sync is a no-op when clean, and repairs tampered or stale mirror entries."""
    config_dir = catalog_env["config_dir"]
    mirror = sync_builtin_skills(config_dir)
    snow_file = mirror / "snow" / "SKILL.md"
    before_stat = snow_file.stat()
    assert sync_builtin_skills(config_dir) == mirror
    after_stat = snow_file.stat()
    assert (after_stat.st_ino, after_stat.st_mtime_ns) == (
        before_stat.st_ino,
        before_stat.st_mtime_ns,
    )
    # Tamper with content, add a stale skill dir, a stray file, and a symlink.
    snow_file.write_text("tampered", encoding="utf-8")
    stale_dir = mirror / "retired-builtin"
    stale_dir.mkdir()
    (stale_dir / "SKILL.md").write_text("stale", encoding="utf-8")
    stray = mirror / "stray.txt"
    stray.write_text("extra", encoding="utf-8")
    link = mirror / "snow" / "link.md"
    link.symlink_to(catalog_env["workspace"])
    catalog = discover_skills(catalog_env["workspace"], config_dir)
    assert [e.name for e in catalog.entries] == list(BUILTIN_NAMES)
    assert "{{DELEGATION_AGENT" not in snow_file.read_text(encoding="utf-8")
    assert "- `codex`" in snow_file.read_text(encoding="utf-8")
    assert not stale_dir.exists()
    assert not stray.exists()
    assert not link.exists() and not link.is_symlink()


def test_builtin_materialization_falls_back_when_config_dir_unwritable(
    catalog_env, log_capture
) -> None:
    """When the builtin mirror cannot be written, discovery logs and falls back to package files."""
    mirror = builtin_skills_dir(catalog_env["config_dir"])
    mirror.parent.mkdir(parents=True, exist_ok=True)
    mirror.symlink_to(catalog_env["workspace"])
    catalog = discover_skills(catalog_env["workspace"], catalog_env["config_dir"])
    assert [e.name for e in catalog.entries] == list(BUILTIN_NAMES)
    assert catalog.find("snow").path == _SNOW_TEMPLATE
    assert "{{DELEGATION_AGENT" not in skill_body(catalog.find("snow"))
    assert "agent_skill_sync" in log_capture.getvalue()


def test_skill_written_with_file_tools_is_rediscovered_and_invocable(catalog_env) -> None:
    """What skill-creator does with the file tools: mkdir, Write, verify, then
    Edit. The skill is discovered and invocable at once and joins the ledger."""
    from snow_agent.core.agent_tools import FileChange

    tools = _toolset(catalog_env)
    root = catalog_env["project"] / "release-notes"
    document = VALID_FRONTMATTER.format(name="release-notes", description="Use for release notes.")
    assert tools.execute("Bash", {"command": f"mkdir -p '{root}/references'"})["ok"]
    assert tools.execute("Write", {"file_path": str(root / "SKILL.md"), "content": document})["ok"]
    assert tools.execute(
        "Write", {"file_path": str(root / "references" / "style.md"), "content": "style guide"}
    )["ok"]
    entry = tools.list_skills().find("release-notes")
    assert entry is not None and entry.source == "project"
    invocation = tools.resolve_skill("/release-notes 1.2.0")
    assert invocation.text.splitlines()[0] == "/release-notes 1.2.0"
    assert "Body of release-notes." in invocation.text
    assert str(root) in invocation.text
    assert tools.changed_files() == (
        FileChange(".agents/skills/release-notes/SKILL.md", "created"),
        FileChange(".agents/skills/release-notes/references/style.md", "created"),
    )
    # The verify step of the skill: read back, and every referenced file exists.
    assert "Body of release-notes." in _text(tools.execute("Read", {"file_path": str(entry.path)}))
    listed = tools.execute("Glob", {"pattern": f"{root}/**/*"})
    assert [Path(p).name for p in listed["data"]["paths"]] == ["SKILL.md", "style.md"]
    # An update through Edit changes what the next invocation loads.
    edited = tools.execute(
        "Edit",
        {
            "file_path": str(root / "SKILL.md"),
            "old_string": "Body of release-notes.",
            "new_string": "Updated body.",
        },
    )
    assert edited["ok"]
    assert "Updated body." in tools.resolve_skill("/release-notes").text
    assert tools.changed_files()[0] == FileChange(
        ".agents/skills/release-notes/SKILL.md", "created"
    )


# ---- explicit invocation ------------------------------------------------------------


def test_skill_command_parsing() -> None:
    assert skill_command("/s-plan v2 add a login") == ("s-plan", "v2 add a login")
    assert skill_command("/snow") == ("snow", "")
    assert skill_command("/snow  spaced\nsecond line ") == ("snow", "spaced\nsecond line")
    assert skill_command("please run /snow") is None
    assert skill_command("/ snow") is None
    assert skill_command("/missing-skill x") == ("missing-skill", "x")


def test_plain_prompt_skips_skill_discovery(catalog_env, monkeypatch) -> None:
    tools = _toolset(catalog_env)
    monkeypatch.setattr(tools, "list_skills", lambda: pytest.fail("unexpected skill scan"))
    assert tools.resolve_skill("explain /snow") is None


def test_resolve_skill_matches_known_skills_only(catalog_env) -> None:
    tools = _toolset(catalog_env)
    assert tools.resolve_skill("explain /snow") is None
    assert tools.resolve_skill("/missing") is None
    assert tools.resolve_skill("/ snow") is None
    invocation = tools.resolve_skill("/SNOW check the tasks")
    assert invocation is not None
    assert invocation.name == "snow" and invocation.source == "builtin"
    assert invocation.text.splitlines()[:1] == ["/snow check the tasks"]
    snow_dir = tools.list_skills().find("snow").path.parent
    assert f'Skill "snow" [builtin] ({snow_dir}).' in invocation.text
    assert "## How to call" in invocation.text


def test_request_carries_skill_summary_then_the_explicit_body(
    catalog_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session seeds the skill summary; an explicit command hands the body
    to exactly the request of that task."""
    write_skill(catalog_env["project"], "extra", "Extra project skill.")
    fake = FakeAdapter([_final("done"), _final("again")])
    monkeypatch.setattr(agent_loop, "build_adapter", lambda _entry, *_args: fake)
    tools = _toolset(catalog_env)
    session = AgentSession(OPENAI_ENTRY, tools, primer=tools.primer())
    _collect(session, tools.resolve_skill("/extra with an argument").text)
    _collect(session, "a plain follow-up")
    summary = fake.requests[0]["history"][0]["parts"][0].text
    extra = tools.list_skills().find("extra")
    assert f"- extra [project] {extra.path}: Extra project skill." in summary
    assert "Body of extra." not in summary
    first = fake.requests[0]["history"][-1]["parts"][0].text
    assert first.startswith("/extra with an argument\n")
    assert f'Skill "extra" [project] ({extra.path.parent}).' in first and "Body of extra." in first
    # The body reaches only its own task; the summary rides every request.
    assert "Body of extra." not in fake.requests[1]["history"][-1]["parts"][0].text
    assert fake.requests[1]["history"][0]["parts"][0].text == summary


def test_loop_delivers_a_promoted_skill_command_with_its_body(
    catalog_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A queued /{skill} item promoted to steer reaches the model with the
    body while the item keeps the typed command for display and recall."""
    write_skill(catalog_env["project"], "extra", "Extra project skill.")
    fake = FakeAdapter([_final("done")])
    monkeypatch.setattr(agent_loop, "build_adapter", lambda _entry, *_args: fake)
    tools = _toolset(catalog_env)
    invocation = tools.resolve_skill("/extra steer me")
    inbox = SessionInbox()
    item = inbox.enqueue("/extra steer me", "queue", task_text=invocation.text)
    promoted = inbox.promote_oldest_queue()
    assert (promoted.id, promoted.text, promoted.delivery) == (item.id, item.text, "steer")
    assert promoted.task_text == invocation.text
    events = _collect(AgentSession(OPENAI_ENTRY, tools, inbox=inbox), "first task")
    assert isinstance(events[-1], TurnFinished)
    assert [event.texts for event in events if isinstance(event, SteerInjected)] == [
        ("/extra steer me",)
    ]
    # One injection point: a steer pending when a request is due joins it at
    # the loop top (the rule that also resumes a quota-paused request), so
    # the promoted skill body rides the turn's first request as-is.
    assert len(fake.requests) == 1
    merged = fake.requests[0]["history"][-1]["parts"][0].text
    assert merged == promoted.task_text
    assert "Body of extra." in merged


# ---- agent run -----------------------------------------------------------------------


class ScriptedTurnSession:
    """Minimal AgentSession double returning one finished turn."""

    def __init__(self) -> None:
        self.turn_texts: list[str] = []

    async def run_turn(self, user_text: str, api_key: str) -> Any:
        del api_key
        self.turn_texts.append(user_text)
        yield TurnFinished("ok", ())


class RunCapture:
    """Stands in for the runtime's root-session factory and keeps what it was asked."""

    session: ScriptedTurnSession | None = None
    tools: Any = None
    primer: str | None = None

    def factory(
        self, entry: Any, tools: Any, limits: Any = None, primer: str | None = None
    ) -> Any:
        del entry, limits
        self.tools = tools
        self.primer = primer
        self.session = ScriptedTurnSession()
        return self.session


def _agent_run_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, RunCapture]:
    capture = RunCapture()
    from snow_agent.core.agent_runtime.session import assembly as session_assembly

    monkeypatch.setattr(session_assembly, "build_root_session", capture.factory)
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
    return workspace, capture


def test_agent_run_seeds_the_primer_and_resolves_skill_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, capture = _agent_run_env(tmp_path, monkeypatch)
    write_skill(project_skills_dir(workspace), "extra", "Use in run.")
    result = services.agent_run_task("/extra do it", None, None, str(workspace))
    assert result["reply"] == "ok"
    assert isinstance(capture.tools, AgentTools)
    for name in ("browser", "snow", "skill-creator", "plan-drafting"):
        assert f"- {name} [builtin] " in capture.primer
    assert "- extra [project] " in capture.primer
    first_session = capture.session
    assert first_session.turn_texts[0].splitlines()[0] == "/extra do it"
    assert "Body of extra." in first_session.turn_texts[0]
    # The stored turn keeps the command, not the skill body.
    stored = services.agent_sessions_show(result["session_id"])["turns"][0]
    assert "/extra do it" in stored["user_preview"]
    assert "Body of extra." not in stored["user_preview"]
    services.agent_run_task("a plain task", None, None, str(workspace))
    assert capture.session is not first_session
    assert capture.session.turn_texts == ["a plain task"]


# ---- subagent roles ------------------------------------------------------------------


def test_role_files_may_list_retired_tools(catalog_env) -> None:
    roles_dir = catalog_env["config_dir"] / "subagent"
    for name, tool_list in (
        ("legacy", ["Read", "Subagent", "Skill", "Snow", "SkillCreate"]),
        ("typo", ["Read", "Oops"]),
    ):
        path = roles_dir / name / "config.yaml"
        path.parent.mkdir(parents=True)
        path.write_text(
            yaml.safe_dump(
                {
                    "description": "Custom role description",
                    "model": "default",
                    "thinking": "default",
                    "tools": tool_list,
                    "system_prompt": "CUSTOM SYSTEM INSTRUCTIONS",
                    "tag": "amber",
                }
            ),
            encoding="utf-8",
        )
    roles = _toolset(catalog_env).load_subagent_roles()
    # Earlier role files keep loading; the retired names grant nothing.
    assert roles.get("legacy").tools == {"Read"}
    with pytest.raises(SnowError) as err:
        roles.get("typo")
    assert err.value.code == "subagent_role_invalid"


def test_shipped_explore_role_lists_no_retired_tool() -> None:
    from importlib.resources import files

    text = files("snow_agent.core").joinpath("subagent_roles/explore.yaml").read_text(
        encoding="utf-8"
    )
    tool_list = yaml.safe_load(text)["tools"]
    assert "Read" in tool_list and not set(tool_list) & set(RETIRED_TOOLS)


# ---- TUI ----------------------------------------------------------------------------


def _tui_app(catalog_env: dict[str, Path], session: Any) -> Any:
    """The real TUI App over real AgentTools and a scripted session."""
    first, second = make_entries(catalog_env["config_dir"])
    return tui.AgentTuiApp(
        entries=(first, second),
        entry=first,
        tools=_toolset(catalog_env),
        workspace=catalog_env["workspace"],
        session_factory=lambda entry, tools, thinking=None: session,
    )


def _conversation_text(app: Any) -> str:
    """The transcript text with SGR styling stripped."""
    return re.sub(r"\x1b\[[0-9;]*m", "", app.transcript_text)


def _menu(app: Any) -> str:
    return str(app.query_one("#command-menu", Static).content)


async def _focused_input(app: Any, pilot: Any) -> Any:
    await pilot.pause()
    box = app.query_one("#input", TextArea)
    box.focus()
    await pilot.pause()
    return box


def test_command_table_keeps_system_commands_only() -> None:
    names = [cmd["name"] for cmd in CHAT_COMMANDS]
    assert {"/help", "/model", "/connect", "/goal", "/exit"} <= set(names)
    assert not {"/skills", "/skill"} & set(names)


def test_slash_candidates_list_effective_skills_with_their_source(catalog_env) -> None:
    write_skill(catalog_env["global"], "greet", "Global greeting.")
    write_skill(catalog_env["project"], "extra", "Extra project skill.")
    write_skill(catalog_env["project"], "snow", "Project snow override.")
    write_skill(catalog_env["project"], "model", "A skill shadowed by a system command.")
    app = _tui_app(catalog_env, FakeTuiSession({}, turns=[[]]))
    candidates = app.slash_candidates()
    by_name: dict[str, list[dict[str, str]]] = {}
    for candidate in candidates:
        by_name.setdefault(candidate["name"], []).append(candidate)
    # System commands come first and keep their own entry.
    assert [c["name"] for c in candidates[: len(CHAT_COMMANDS)]] == [
        c["name"] for c in CHAT_COMMANDS
    ]
    assert by_name["/model"] == [CHAT_COMMANDS[1]]
    assert by_name["/skill-creator"][0]["description"].startswith("skill · builtin · ")
    assert by_name["/greet"][0]["description"] == "skill · global · Global greeting."
    assert by_name["/extra"][0]["description"] == "skill · project · Extra project skill."
    # Same name in two layers: only the effective entry is offered.
    assert [c["description"] for c in by_name["/snow"]] == [
        "skill · project · Project snow override."
    ]
    assert by_name["/snow"][0]["usage"] == "/snow"
    assert by_name["/snow"][0]["completion"] == "/snow "
    assert "/skills" not in by_name


def test_tui_slash_menu_shows_the_skill_source(catalog_env) -> None:
    async def drive() -> None:
        session = FakeTuiSession({}, turns=[[]])
        app = _tui_app(catalog_env, session)
        async with app.run_test(size=(100, 24)) as pilot:
            await _focused_input(app, pilot)
            await type_text(pilot, "/sn")
            assert app.query_one("#command-menu", Static).display
            assert "› /snow" in _menu(app)
            assert "skill · builtin · " in _menu(app)
            assert session.turn_texts == []

    asyncio.run(drive())


def test_tui_menu_and_command_pick_up_a_skill_created_mid_session(catalog_env) -> None:
    async def drive() -> None:
        session = FakeTuiSession({}, turns=[[TurnFinished("ok", ())]])
        app = _tui_app(catalog_env, session)
        async with app.run_test(size=(100, 24)) as pilot:
            await _focused_input(app, pilot)
            await type_text(pilot, "/fresh")
            assert app.query_one("#command-menu", Static).display is False
            await pilot.press("enter")
            await wait_until(
                lambda: "Unknown command '/fresh'" in _conversation_text(app), pilot
            )
            assert session.turn_texts == []
            # Written while the session runs, as skill-creator does.
            write_skill(catalog_env["project"], "fresh", "Freshly created.")
            app._input.set_draft("")
            await type_text(pilot, "/fres")
            assert "› /fresh" in _menu(app)
            assert "skill · project · Freshly created." in _menu(app)
            await type_text(pilot, "h go")
            await pilot.press("enter")
            await wait_until(lambda: session.turn_texts, pilot)
            assert session.turn_texts[0].startswith("/fresh go\n")
            assert "Body of fresh." in session.turn_texts[0]

    asyncio.run(drive())


@pytest.mark.parametrize(
    ("command", "source", "marker"),
    [
        ("/skill-creator", "builtin", "# skill-creator"),
        ("/snow", "builtin", "# snow"),
        ("/greet to the team", "global", "# greet"),
        ("/extra for the release", "project", "# extra"),
    ],
)
def test_tui_skill_command_hands_body_and_args_to_the_turn(
    catalog_env, command, source, marker
) -> None:
    write_skill(catalog_env["global"], "greet", "Global greeting.")
    write_skill(catalog_env["project"], "extra", "Extra project skill.")

    async def drive() -> None:
        session = FakeTuiSession({}, turns=[[TurnFinished("ok", ())]])
        app = _tui_app(catalog_env, session)
        async with app.run_test(size=(100, 24)) as pilot:
            box = await _focused_input(app, pilot)
            await type_text(pilot, command)
            await pilot.press("enter")
            await wait_until(lambda: session.turn_texts, pilot)
            [text] = session.turn_texts
            # The command line and the text after it arrive with the body.
            assert text.splitlines()[0] == command
            name = command.partition(" ")[0][1:]
            assert f'Skill "{name}" [{source}] (' in text
            assert marker in text
            assert f"❯ {command}" in _conversation_text(app)
            assert box.text == ""

    asyncio.run(drive())


def test_tui_tab_completes_a_skill_command(catalog_env) -> None:
    async def drive() -> None:
        session = FakeTuiSession({}, turns=[[TurnFinished("ok", ())]])
        app = _tui_app(catalog_env, session)
        async with app.run_test(size=(100, 24)) as pilot:
            box = await _focused_input(app, pilot)
            await type_text(pilot, "/sno")
            await pilot.press("tab")
            await pilot.pause()
            assert box.text == "/snow "
            await type_text(pilot, "list my tasks")
            await pilot.press("enter")
            await wait_until(lambda: session.turn_texts, pilot)
            assert session.turn_texts[0].splitlines()[0] == "/snow list my tasks"
            assert "# snow" in session.turn_texts[0]

    asyncio.run(drive())


def test_tui_skill_fragment_follows_prefix_matches_and_keeps_args(catalog_env) -> None:
    write_skill(catalog_env["project"], "s-commit")
    write_skill(catalog_env["global"], "compare")

    async def drive() -> None:
        session = FakeTuiSession({}, turns=[[TurnFinished("ok", ())]])
        app = _tui_app(catalog_env, session)
        async with app.run_test(size=(100, 24)) as pilot:
            box = await _focused_input(app, pilot)
            await type_text(pilot, "/com")
            assert [line.strip("› ").split()[0] for line in _menu(app).splitlines()] == [
                "/compact", "/compare", "/s-commit",
            ]
            await type_text(pilot, " staged files")
            await pilot.press("down", "down", "tab")
            assert box.text == "/s-commit staged files"
            assert not session.turn_texts

            box.set_draft("/mit staged files")
            await pilot.pause()
            assert "› /s-commit" in _menu(app)
            await pilot.press("enter")
            await wait_until(lambda: session.turn_texts, pilot)
            assert session.turn_texts[0].startswith("/s-commit staged files\n")
            assert "Body of s-commit." in session.turn_texts[0]

    asyncio.run(drive())


def test_tui_skill_command_waits_for_the_running_turn(catalog_env) -> None:
    write_skill(catalog_env["project"], "extra", "Extra project skill.")

    async def drive() -> None:
        session = FakeTuiSession(
            {},
            turns=[[WaitCancel(), TurnCancelled(())], [TurnFinished("two", ())]],
        )
        app = _tui_app(catalog_env, session)
        async with app.run_test(size=(100, 24)) as pilot:
            await _focused_input(app, pilot)
            await type_text(pilot, "first")
            await pilot.press("enter")
            await wait_until(lambda: app.turn_running, pilot)
            await type_text(pilot, "/extra later arg")
            await pilot.press("enter")
            await wait_until(
                lambda: [item.text for item in app.pending_queues] == ["/extra later arg"],
                pilot,
            )
            # Queue semantics: never injected into the unrelated running turn.
            assert session.turn_texts == ["first"]
            assert "Body of extra." in app.pending_queues[0].task_text
            session.cancel()
            await wait_until(lambda: len(session.turn_texts) == 2, pilot)
            assert session.turn_texts[1].startswith("/extra later arg\n")
            assert "Body of extra." in session.turn_texts[1]

    asyncio.run(drive())


def test_tui_recalled_skill_command_keeps_the_typed_text(catalog_env) -> None:
    write_skill(catalog_env["project"], "extra", "Extra project skill.")

    async def drive() -> None:
        session = FakeTuiSession(
            {},
            turns=[[WaitCancel(), TurnCancelled(())], [TurnFinished("two", ())]],
        )
        app = _tui_app(catalog_env, session)
        async with app.run_test(size=(100, 24)) as pilot:
            box = await _focused_input(app, pilot)
            await type_text(pilot, "first")
            await pilot.press("enter")
            await wait_until(lambda: app.turn_running, pilot)
            await type_text(pilot, "/extra later arg")
            await pilot.press("enter")
            await wait_until(lambda: app.pending_queues, pilot)
            await pilot.press("ctrl+c")
            await wait_until(lambda: not app.turn_running, pilot)
            assert app.queue_paused is True
            await pilot.press("up")
            await pilot.pause()
            assert app._exit_window_open is False
            assert box.text == "/extra later arg"
            assert app.pending_queues == ()
            await pilot.press("enter")
            await wait_until(lambda: len(session.turn_texts) == 2, pilot)
            assert session.turn_texts[1].startswith("/extra later arg\n")
            assert "Body of extra." in session.turn_texts[1]

    asyncio.run(drive())


def test_tui_system_command_keeps_its_name_over_a_skill(catalog_env) -> None:
    write_skill(catalog_env["project"], "model", "A skill called model.")

    async def drive() -> None:
        session = FakeTuiSession({}, turns=[[]])
        app = _tui_app(catalog_env, session)
        async with app.run_test(size=(100, 24)) as pilot:
            assert [c["name"] for c in app.slash_candidates()].count("/model") == 1
            await _focused_input(app, pilot)
            await type_text(pilot, "/model")
            await pilot.press("enter")
            await pilot.pause()
            assert len(app.screen_stack) > 1  # the system command's picker opened
            assert session.turn_texts == []

    asyncio.run(drive())


def test_tui_unknown_skill_name_reports_unknown_command(catalog_env) -> None:
    async def drive() -> None:
        session = FakeTuiSession({}, turns=[[]])
        app = _tui_app(catalog_env, session)
        async with app.run_test(size=(100, 24)) as pilot:
            box = await _focused_input(app, pilot)
            await type_text(pilot, "/ghost")
            await pilot.press("enter")
            await wait_until(
                lambda: "Unknown command '/ghost'" in _conversation_text(app), pilot
            )
            assert session.turn_texts == []
            assert box.text == "/ghost"

    asyncio.run(drive())


def test_tui_unreadable_skill_reports_the_error(catalog_env, monkeypatch) -> None:
    def boom(self: AgentTools, text: str) -> None:
        del self, text
        raise SnowError(
            "skill_unreadable",
            "The skill file could not be read.",
            next_steps=("Check the file permissions and encoding, then retry.",),
        )

    monkeypatch.setattr(AgentTools, "resolve_skill", boom)

    async def drive() -> None:
        session = FakeTuiSession({}, turns=[[]])
        app = _tui_app(catalog_env, session)
        async with app.run_test(size=(100, 24)) as pilot:
            box = await _focused_input(app, pilot)
            await type_text(pilot, "/snow")
            await pilot.press("enter")
            await wait_until(lambda: "error[skill_unreadable]" in _conversation_text(app), pilot)
            assert "next: Check the file permissions and encoding, then retry." in (
                _conversation_text(app)
            )
            assert session.turn_texts == []
            assert box.text == ""

    asyncio.run(drive())


def test_tui_without_skill_tools_keeps_system_commands(tmp_path: Path) -> None:
    async def drive() -> None:
        first, second = make_entries(tmp_path)
        session = FakeTuiSession({}, turns=[[]])
        app = tui.AgentTuiApp(
            entries=(first, second),
            entry=first,
            tools=WorkspaceTools(tmp_path),
            workspace=tmp_path,
            session_factory=lambda entry, tools, thinking=None: session,
        )
        async with app.run_test(size=(100, 24)) as pilot:
            assert [c["name"] for c in app.slash_candidates()] == [
                c["name"] for c in CHAT_COMMANDS
            ]
            await _focused_input(app, pilot)
            await type_text(pilot, "/snow")
            assert app.query_one("#command-menu", Static).display is False
            await pilot.press("enter")
            await wait_until(
                lambda: "Unknown command '/snow'" in _conversation_text(app), pilot
            )
            assert session.turn_texts == []

    asyncio.run(drive())
