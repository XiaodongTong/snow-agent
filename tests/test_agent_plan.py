"""Plan mode of the built-in agent: policy, the read-only tool set, subagent
roles, the primer, and the two tools that park the turn until the user
answers. Loop tests run :class:`AgentSession` against a scripted adapter; the
host side of the bridge is a plain callback, so no TUI is involved here.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from snow_agent.core import agent_loop
from snow_agent.core.agent_capability_tools import AgentTools
from snow_agent.core.agent_loop import (
    AgentSession,
    ToolCallFinished,
    ToolCallStarted,
    TurnCancelled,
    TurnFailed,
    TurnFinished,
)
from snow_agent.core.agent_models import ModelEntry
from snow_agent.core.agent_plan import (
    AUTO,
    PLAN,
    PLAN_MODE_DIRECTIVE,
    PLAN_TOOL,
    QUESTION_TOOL,
    InteractionChannel,
    InteractionUnavailable,
    InvalidParams,
    parse_plan,
    parse_questions,
)
from snow_agent.core.agent_session_codec import deserialize_part, serialize_part
from snow_agent.core.agent_subagent_roles import SubagentRoles, load_subagent_roles, plan_roles
from snow_agent.core.agent_tools import WorkspaceTools
from snow_agent.core.errors import SnowError
from snow_agent.core.model_limits import LimitSignal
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
from snow_agent.core.model_transport import ModelLimitError

ENTRY = ModelEntry(
    "local/planner",
    "local",
    "openai",
    "https://example.invalid/v1",
    "planner",
    Path("key"),
)
READ_ONLY = ["Glob", "Grep", "Read", "WebFetch", "WebSearch"]
FULL = ["Glob", "Grep", "Read", "Write", "Edit", "Bash", "WebFetch", "WebSearch"]
INTERACTIVE_AUTO = [*FULL, "EnterWorktree"]
ROOT_TOOLS = [*FULL, "HistorySearch", "HistoryRead", "Subagent"]
INTERACTIVE_ROOT = [*FULL, "HistorySearch", "HistoryRead", "EnterWorktree", "Subagent"]
OPTIONS = [
    {"label": "SQLite", "description": "Zero-config, file-based."},
    {"label": "Redis", "description": "Needs a server."},
]
ARGS = {
    "questions": [
        {
            "header": "Storage",
            "question": "Which storage engine should the cache use?",
            "options": OPTIONS,
        },
        {
            "header": "Migrations",
            "question": "How are migrations run?",
            "multiSelect": True,
            "options": [
                {"label": "Alembic", "description": "Generated and automatic."},
                {"label": "Manual", "description": "Written by hand."},
            ],
        },
    ]
}
ANSWER = {
    "answers": [
        {
            "header": "Storage",
            "question": "Which storage engine should the cache use?",
            "answer": ["SQLite"],
        },
        {
            "header": "Migrations",
            "question": "How are migrations run?",
            "answer": ["Alembic", "Manual"],
        },
    ]
}
PLAN_ARGS = {"plan": "# Cache plan\n1. Add the store.", "suggested_path": "docs/plans/cache.md"}


def asked(question: dict | None = None, **changes: Any) -> dict:
    """``AskUserQuestion`` params around one valid question, with overrides."""
    item = {"header": "Storage", "question": "Which storage engine?", "options": OPTIONS}
    item.update(question or {})
    return {"questions": [item], **changes}


def outcomes(events: list[Any]) -> dict[str, Any]:
    """call id -> result envelope, from a turn's finished tool calls."""
    return {
        event.call_id: event.result
        for event in events
        if isinstance(event, ToolCallFinished)
    }


def install_adapter(monkeypatch: pytest.MonkeyPatch, script: Any) -> list[Any]:
    """Script the model: ``script(entry, history, schemas)`` answers text or calls."""
    requests: list[Any] = []

    class Adapter:
        def __init__(self, entry: ModelEntry, session_id: str | None = None) -> None:
            self.entry = entry

        async def stream(self, history: Any, schemas: Any, key: str, *, thinking: Any = None):
            requests.append((history, [dict(schema) for schema in schemas]))
            response = script(self.entry, history, schemas)
            if inspect.isawaitable(response):
                response = await response
            if isinstance(response, str):
                yield TextDelta(response)
                parts: tuple[Any, ...] = (TextPart(response),)
            else:
                calls = tuple(response)
                for call in calls:
                    yield call
                parts = tuple(
                    ToolCallPart(
                        call.call_id, call.name, call.arguments, json.dumps(call.arguments)
                    )
                    for call in calls
                )
            yield AssistantDone(NeutralMessage("assistant", parts))
            yield StreamDone()

    monkeypatch.setattr(agent_loop, "build_adapter", Adapter)
    return requests


def turn(session: AgentSession, task: str = "plan it") -> list[Any]:
    async def drive() -> list[Any]:
        return [event async for event in session.run_turn(task, "planner-secret")]

    return asyncio.run(drive())


def results(history: Any) -> dict[str, Any]:
    """call id -> result envelope, from the neutral history."""
    return {
        part.call_id: json.loads(part.content)
        for message in history
        for part in message.parts
        if isinstance(part, ToolResultPart)
    }


def names(schemas: list[dict]) -> list[str]:
    return [schema["name"] for schema in schemas]


def write_role(config: Path, role_id: str, tools: Any) -> None:
    path = config / "subagent" / role_id / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(
            {
                "description": f"{role_id} description",
                "model": "default",
                "thinking": "default",
                "tools": tools,
                "system_prompt": f"{role_id.upper()} INSTRUCTIONS",
                "tag": "amber",
            }
        ),
        encoding="utf-8",
    )


def wait_until(predicate: Any, timeout: float = 5.0) -> None:
    """Block the test thread until ``predicate`` holds (the tool parks elsewhere)."""
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not met before timeout"
        time.sleep(0.01)


# ---- the tool set in each mode -------------------------------------------------


def dismiss(request: Any) -> dict:
    """A host answer for a question the user dismissed."""
    return {"answers": []}


def test_auto_is_the_full_tool_set_and_never_offers_the_interactive_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_adapter(monkeypatch, lambda entry, history, schemas: "ok")
    tools = AgentTools(tmp_path, config_dir=tmp_path / "config")
    tools.interaction.bind(
        lambda request: tools.interaction.respond(request.id, dismiss(request))
    )  # a host is attached: still Auto-only
    session = AgentSession(ENTRY, tools, primer=tools.primer())
    assert tools.mode == session.mode == AUTO
    assert names(tools.schemas()) == INTERACTIVE_AUTO
    assert names(session._schemas()) == INTERACTIVE_ROOT
    assert not tools.allows(QUESTION_TOOL) and not tools.allows(PLAN_TOOL)
    refused = tools.execute(QUESTION_TOOL, ARGS)
    assert refused["error"]["code"] == "unknown_tool"
    assert tools.execute(PLAN_TOOL, PLAN_ARGS)["error"]["code"] == "unknown_tool"
    # The plan tools never reach the model either, whatever the turn does.
    turn(session)
    assert names(session._schemas()) == INTERACTIVE_ROOT


def test_plan_mode_is_read_only_on_both_layers(tmp_path: Path) -> None:
    tools = AgentTools(tmp_path, config_dir=tmp_path / "config")
    tools.set_mode(PLAN)
    assert names(tools.schemas()) == READ_ONLY  # no host yet: no interactive tools
    for name, params in (
        ("Write", {"file_path": "out.txt", "content": "no\n"}),
        ("Edit", {"file_path": "out.txt", "old_string": "a", "new_string": "b"}),
        ("Bash", {"command": "echo hi > made.txt"}),
    ):
        assert not tools.allows(name)
        refused = tools.execute(name, params)
        assert refused["error"]["code"] == "tool_not_allowed"
        assert "Plan mode" in refused["error"]["message"]
    assert not (tmp_path / "out.txt").exists() and not (tmp_path / "made.txt").exists()
    (tmp_path / "note.md").write_text("plan\n", encoding="utf-8")
    assert tools.execute("Glob", {"pattern": "*.md"})["data"]["paths"] == ["note.md"]
    assert tools.execute("Read", {"file_path": "note.md"})["ok"] is True
    # Back to Auto: the full set returns and nothing Plan-only leaks in.
    tools.set_mode(AUTO)
    assert names(tools.schemas()) == FULL
    assert tools.execute("Write", {"file_path": "out.txt", "content": "yes\n"})["ok"] is True


def test_plan_tools_need_both_plan_mode_and_an_attached_host(tmp_path: Path) -> None:
    tools = AgentTools(tmp_path, config_dir=tmp_path / "config")
    channel = tools.interaction
    assert channel is not None and not channel.attached
    # agent run never binds a host: the tools stay out even if a mode were set.
    tools.set_mode(PLAN)
    assert names(tools.schemas()) == READ_ONLY
    assert tools.execute(QUESTION_TOOL, ARGS)["error"]["code"] == "unknown_tool"

    def host(request: Any) -> None:
        channel.respond(request.id, dismiss(request))

    channel.bind(host)
    assert names(tools.schemas()) == [*READ_ONLY, QUESTION_TOOL, PLAN_TOOL]
    assert tools.execute(QUESTION_TOOL, ARGS)["data"] == {"answers": [], "cancelled": True}
    tools.set_mode(AUTO)
    assert names(tools.schemas()) == [*FULL, "EnterWorktree"]
    assert tools.execute(PLAN_TOOL, PLAN_ARGS)["error"]["code"] == "unknown_tool"
    assert not tools.allows(QUESTION_TOOL) and not tools.allows(PLAN_TOOL)
    tools.set_mode(PLAN)
    channel.unbind(host)
    assert names(tools.schemas()) == READ_ONLY  # the host left: the tools go with it
    assert not tools.allows(QUESTION_TOOL)


def test_a_toolset_without_a_channel_never_exposes_the_plan_tools(tmp_path: Path) -> None:
    parent = AgentTools(tmp_path, config_dir=tmp_path / "config")
    parent.interaction.bind(lambda request: None)
    parent.set_mode(PLAN)
    assert parent.allows(QUESTION_TOOL)
    child = parent.for_subagent(frozenset({"Read", "Bash"}))
    assert child.interaction is None and child.mode == AUTO
    assert names(child.schemas()) == ["Read"]  # the Plan cap follows the role
    assert not child.allows(QUESTION_TOOL)
    assert child.execute(QUESTION_TOOL, ARGS)["error"]["code"] == "unknown_tool"
    parent.set_mode(AUTO)
    assert names(parent.for_subagent(frozenset({"Read", "Bash"})).schemas()) == ["Read", "Bash"]


def test_subagents_of_a_plan_session_stay_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config"
    write_role(config, "reader", ["Read", "Grep", "WebFetch"])
    write_role(config, "runner", ["Read", "Bash"])
    write_role(config, "writer", "*")
    child_schemas: list[list[str]] = []

    def script(entry: ModelEntry, history: Any, schemas: list[dict]) -> Any:
        if history[0].role == "system" and not str(history[0]["content"]).startswith("## Plan"):
            # A subagent: its role prompt leads. Plan mode also has a system head.
            child_schemas.append(names(schemas))
            task = next(message["content"] for message in reversed(history) if message.role == "user")
            paired = results(history)
            if not paired:
                return [
                    ToolCall(
                        "edit",
                        "Edit",
                        {"file_path": "x.txt", "old_string": "a", "new_string": "b"},
                    ),
                    ToolCall("bash", "Bash", {"command": "echo x > made.txt"}),
                    ToolCall("ask", QUESTION_TOOL, ARGS),
                ]
            assert paired["edit"]["error"]["code"] == "unknown_tool"
            assert paired["bash"]["error"]["code"] == "unknown_tool"
            assert paired["ask"]["error"]["code"] == "unknown_tool"
            return f"explored {task}"
        paired = results(history)
        if not paired:
            return [
                ToolCall("general", "Subagent", {"role": "general", "task": "change it"}),
                ToolCall("runner", "Subagent", {"role": "runner", "task": "run it"}),
                ToolCall("explore", "Subagent", {"role": "explore", "task": "look around"}),
                ToolCall("reader", "Subagent", {"role": "reader", "task": "read up"}),
            ]
        return "planned"

    install_adapter(monkeypatch, script)
    tools = AgentTools(tmp_path, config_dir=config)
    tools.set_mode(PLAN)
    session = AgentSession(ENTRY, tools, primer=tools.primer())
    schema = next(item for item in session._schemas() if item["name"] == "Subagent")
    listed = schema["description"].split("Available roles:\n", 1)[1]
    assert "explore:" in listed and "reader:" in listed
    assert "general" not in listed and "runner" not in listed and "writer" not in listed
    events = turn(session)
    assert isinstance(events[-1], TurnFinished) and events[-1].reply == "planned"
    paired = outcomes(events)
    assert paired["general"]["error"]["code"] == "subagent_role_not_allowed"
    assert "Plan mode" in paired["general"]["error"]["message"]
    assert paired["runner"]["error"]["code"] == "subagent_role_not_allowed"
    assert paired["explore"]["ok"] and paired["reader"]["ok"]
    # explore runs two requests (the refused calls, then its answer), so does reader
    reader = ["Grep", "Read", "WebFetch"]  # workspace order, not the role file order
    assert child_schemas.count(READ_ONLY) == 2
    assert child_schemas.count(reader) == 2
    assert len(child_schemas) == 4
    assert not (tmp_path / "made.txt").exists()
    # Auto restores every role with its full tools.
    session.set_mode(AUTO)
    roles = session._visible_roles()
    assert roles is not None and set(roles.roles) == {
        "browser", "explore", "general", "reader", "runner", "writer",
    }
    assert "Bash" in roles.roles["explore"].tools


def test_plan_roles_keep_errors_and_the_original_roles_untouched(tmp_path: Path) -> None:
    config = tmp_path / "config"
    write_role(config, "legacy", ["Read", "Skill"])
    (config / "subagent" / "broken").mkdir(parents=True)
    (config / "subagent" / "broken" / "config.yaml").write_text("tools: [", encoding="utf-8")
    roles = load_subagent_roles(config, FULL)
    visible = plan_roles(roles)
    assert set(visible.roles) == {"explore", "legacy"}
    assert visible.roles["explore"].tools == set(READ_ONLY)
    assert visible.roles["legacy"].tools == {"Read"}
    assert "Bash" in roles.roles["explore"].tools  # the Auto view is not modified
    assert set(roles.roles) == {"browser", "explore", "general", "legacy"}
    for role_id in ("general", "broken"):
        with pytest.raises(SnowError) as captured:
            visible.get(role_id)
    assert captured.value.code == "subagent_role_invalid"
    with pytest.raises(SnowError) as captured:
        visible.get("general")
    assert captured.value.code == "subagent_role_not_allowed"
    with pytest.raises(SnowError) as captured:
        visible.get("missing")
    assert captured.value.code == "subagent_role_not_found"
    assert isinstance(visible, SubagentRoles) and visible.directory == roles.directory


# ---- the mode in the session ------------------------------------------------------


def test_the_primer_head_states_the_current_mode(tmp_path: Path) -> None:
    tools = AgentTools(tmp_path, config_dir=tmp_path / "config")
    session = AgentSession(ENTRY, tools, primer=tools.primer(), initial_history=())
    head = session.history[0]["content"]
    assert head.startswith("Workspace: ")
    assert PLAN_MODE_DIRECTIVE not in head and session.primer_count == 1

    session.set_mode(PLAN)
    assert session.history[0].role == "system"
    assert session.history[0]["content"] == PLAN_MODE_DIRECTIVE
    assert session.history[1]["content"].startswith("Workspace: ")
    assert PLAN_MODE_DIRECTIVE not in session.history[1]["content"]
    assert session.mode == PLAN and session.primer_count == 2
    primers = [m for m in session.history if str(m["content"]).startswith("Workspace: ")]
    assert len(primers) == 1

    session.set_mode(AUTO)
    assert session.history[0]["content"] == tools.primer()
    assert PLAN_MODE_DIRECTIVE not in repr(session.history)

    # A session built on a Plan toolset (a new or restored one) starts stated too.
    tools.set_mode(PLAN)
    restored = AgentSession(ENTRY, tools, primer=tools.primer())
    assert restored.history[0]["content"].endswith(PLAN_MODE_DIRECTIVE)
    # A subagent states no mode: the parent's mode caps its tools instead.
    child = AgentSession(ENTRY, tools.for_subagent(None), system_prompt="ROLE", depth=1)
    assert PLAN_MODE_DIRECTIVE not in child.history[0]["content"]
    assert child.history[0].role == "system"
    # Tool sets without a mode (the reviewer, plain WorkspaceTools) read as Auto.
    assert AgentSession(ENTRY, WorkspaceTools(tmp_path)).mode == AUTO


def test_switching_modes_is_refused_mid_turn_and_for_unknown_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = asyncio.Event()

    async def script(entry: ModelEntry, history: Any, schemas: list[dict]) -> str:
        await release.wait()
        return "late"

    install_adapter(monkeypatch, script)
    tools = AgentTools(tmp_path, config_dir=tmp_path / "config")
    session = AgentSession(ENTRY, tools, primer=tools.primer())
    with pytest.raises(SnowError) as captured:
        session.set_mode("yolo")
    assert captured.value.code == "invalid_arguments" and session.mode == AUTO
    with pytest.raises(SnowError) as captured:
        tools.set_mode("yolo")
    assert captured.value.code == "invalid_arguments"

    async def scenario() -> tuple[list[Any], SnowError]:
        running = asyncio.ensure_future(_collect(session.run_turn("slow", "planner-secret")))
        await asyncio.sleep(0.05)
        with pytest.raises(SnowError) as captured:
            session.set_mode(PLAN)
        error = captured.value
        release.set()
        return await running, error

    events, error = asyncio.run(scenario())
    assert error.code == "turn_in_progress"
    assert session.mode == AUTO and PLAN_MODE_DIRECTIVE not in session.history[0]["content"]
    assert isinstance(events[-1], TurnFinished)


async def _collect(stream: Any) -> list[Any]:
    return [event async for event in stream]


# ---- AskUserQuestion ---------------------------------------------------------------


def test_a_question_parks_the_turn_and_the_same_turn_continues_with_the_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def script(entry: ModelEntry, history: Any, schemas: list[dict]) -> Any:
        if not results(history):
            assert set(READ_ONLY) <= set(names(schemas))
            return [ToolCall("q1", QUESTION_TOOL, ARGS)]
        assert results(history)["q1"] == {"ok": True, "data": {**ANSWER, "cancelled": False}}
        return "SQLite with Alembic and manual migrations"

    requests = install_adapter(monkeypatch, script)
    tools = AgentTools(tmp_path, config_dir=tmp_path / "config")
    seen: list[Any] = []
    lock = threading.Lock()

    def host(request: Any) -> None:
        # The host answers from its own thread, as the TUI does, a moment later.
        with lock:
            seen.append(request)
        threading.Thread(
            target=lambda: (
                time.sleep(0.02),
                tools.interaction.respond(request.id, ANSWER),
            ),
            daemon=True,
        ).start()

    tools.interaction.bind(host)
    tools.set_mode(PLAN)
    session = AgentSession(ENTRY, tools, primer=tools.primer())
    events = turn(session)
    assert isinstance(events[-1], TurnFinished)
    assert events[-1].reply == "SQLite with Alembic and manual migrations"
    assert len(requests) == 2  # one model request before and one after the answer
    assert [event.name for event in events if isinstance(event, ToolCallStarted)] == [QUESTION_TOOL]
    finished = next(event for event in events if isinstance(event, ToolCallFinished))
    assert finished.ok and finished.call_id == "q1"
    assert finished.result == {"ok": True, "data": {**ANSWER, "cancelled": False}}
    assert len(seen) == 1 and seen[0].tool == QUESTION_TOOL
    assert seen[0].questions[0]["header"] == "Storage"
    assert seen[0].questions[1]["multiSelect"] is True
    assert tools.interaction.pending is None
    # The parked call is part of the finished turn like any other tool call.
    assert [part.name for part in session.history[3].parts] == [QUESTION_TOOL]


def test_dismissing_the_question_returns_to_the_model_without_ending_the_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def script(entry: ModelEntry, history: Any, schemas: list[dict]) -> Any:
        if not results(history):
            return [ToolCall("q1", QUESTION_TOOL, ARGS)]
        assert results(history)["q1"] == {"ok": True, "data": {"answers": [], "cancelled": True}}
        return "went with SQLite by default"

    requests = install_adapter(monkeypatch, script)
    tools = AgentTools(tmp_path, config_dir=tmp_path / "config")
    tools.interaction.bind(lambda request: tools.interaction.respond(request.id, {"answers": []}))
    tools.set_mode(PLAN)
    events = turn(AgentSession(ENTRY, tools, primer=tools.primer()))
    assert isinstance(events[-1], TurnFinished)
    assert events[-1].reply == "went with SQLite by default"
    assert len(requests) == 2 and tools.interaction.pending is None


def test_stopping_the_turn_while_parked_cancels_it_and_frees_the_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Any] = []

    def script(entry: ModelEntry, history: Any, schemas: list[dict]) -> Any:
        return [ToolCall("q1", QUESTION_TOOL, ARGS)]  # asked again if the turn went on

    requests = install_adapter(monkeypatch, script)
    tools = AgentTools(tmp_path, config_dir=tmp_path / "config")
    tools.interaction.bind(seen.append)  # the user never answers
    tools.set_mode(PLAN)
    session = AgentSession(ENTRY, tools, primer=tools.primer())

    async def scenario() -> list[Any]:
        running = asyncio.ensure_future(_collect(session.run_turn("plan", "planner-secret")))
        for _ in range(500):
            if tools.interaction.pending is not None:
                break
            await asyncio.sleep(0.01)
        assert tools.interaction.pending is not None and not running.done()
        session.cancel()
        return await asyncio.wait_for(running, 5)

    events = asyncio.run(scenario())
    assert isinstance(events[-1], TurnCancelled)
    assert not [event for event in events if isinstance(event, ToolCallFinished)]
    assert tools.interaction.pending is None and len(seen) == 1
    assert len(requests) == 1  # nothing went back to the model
    assert len(session.history) == 2  # restored: plan system head and primer, no half-paired call
    assert session.mode == PLAN  # a stop leaves the mode alone


def test_interrupting_the_toolset_drops_a_parked_request(tmp_path: Path) -> None:
    tools = AgentTools(tmp_path, config_dir=tmp_path / "config")
    tools.interaction.bind(lambda request: None)
    tools.set_mode(PLAN)
    answers: list[Any] = []
    threading.Thread(
        target=lambda: answers.append(tools.execute(QUESTION_TOOL, ARGS)), daemon=True
    ).start()
    wait_until(lambda: tools.interaction.pending is not None)
    tools.interrupt()  # what every turn exit path does
    wait_until(lambda: answers)
    assert answers == [{"ok": True, "data": {"answers": [], "cancelled": True}}]
    assert tools.interaction.pending is None
    assert tools.execute("Bash", {"command": "echo x"})["error"]["code"] == "tool_not_allowed"


def test_invalid_arguments_return_before_anything_is_shown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Any] = []
    install_adapter(monkeypatch, lambda entry, history, schemas: "done")
    tools = AgentTools(tmp_path, config_dir=tmp_path / "config")
    tools.interaction.bind(seen.append)
    tools.set_mode(PLAN)
    bad_calls = [
        (QUESTION_TOOL, {"questions": []}),
        (QUESTION_TOOL, asked({"options": OPTIONS[:1]})),  # one option is not enough
        (QUESTION_TOOL, asked({"header": "H" * 13})),  # header longer than 12 characters
        (QUESTION_TOOL, asked({"surprise": 1})),  # unknown field
        (QUESTION_TOOL, {"questions": "nope"}),
        (PLAN_TOOL, {"plan": "   ", "suggested_path": "docs/x.md"}),
        (PLAN_TOOL, {"plan": "ok"}),
        (PLAN_TOOL, {"plan": "ok", "suggested_path": "docs/x.md", "extra": True}),
    ]
    for name, params in bad_calls:
        refused = tools.execute(name, params)
        assert refused["error"]["code"] == "invalid_params", (name, params, refused)
    assert seen == [] and tools.interaction.pending is None
    # The same refusals pair with the call inside a turn.
    calls = [ToolCall(f"c{index}", name, params) for index, (name, params) in enumerate(bad_calls)]
    install_adapter(
        monkeypatch, lambda entry, history, schemas: calls if not results(history) else "ok"
    )
    events = turn(AgentSession(ENTRY, tools, primer=tools.primer()))
    assert isinstance(events[-1], TurnFinished)
    refused = outcomes(events)
    assert len(refused) == len(calls)
    assert {item["error"]["code"] for item in refused.values()} == {"invalid_params"}
    assert seen == []


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"questions": [{"header": "H", "question": "Q?"}]}, "missing required parameter"),
        (
            asked({"options": [{"label": "one", "description": "d"}, {"label": "two"}]}),
            "missing required parameter 'description'",
        ),
        (
            asked(
                {
                    "options": [
                        {"label": "one", "description": "d"},
                        {"label": "two", "description": "d"},
                    ],
                    "multiSelect": "yes",
                }
            ),
            "'multiSelect' must be a boolean",
        ),
    ],
)
def test_validation_names_the_offending_field(params: dict, message: str) -> None:
    with pytest.raises(InvalidParams, match=message):
        parse_questions(params)
    assert parse_plan(PLAN_ARGS) == (PLAN_ARGS["plan"], PLAN_ARGS["suggested_path"])
    parsed = parse_questions(ARGS)
    assert [question["header"] for question in parsed] == ["Storage", "Migrations"]
    assert parsed[1]["multiSelect"] is True and parsed[0]["multiSelect"] is False


def test_question_calls_survive_the_session_codec() -> None:
    call = ToolCallPart("q1", QUESTION_TOOL, ARGS, json.dumps(ARGS))
    result = ToolResultPart(
        "q1", QUESTION_TOOL, json.dumps({"ok": True, "data": {**ANSWER, "cancelled": False}})
    )
    assert deserialize_part(serialize_part(call)) == call
    assert deserialize_part(serialize_part(result)) == result


# ---- SubmitPlan: the handoff -------------------------------------------------------


def handoff_host(tools: AgentTools, session: AgentSession, decision: dict) -> Any:
    """A host that answers the next request from the UI thread's point in time."""
    seen: list[Any] = []

    def host(request: Any) -> None:
        seen.append(request)
        if decision["decision"] != "revise":
            session.set_mode(AUTO, during_turn=True)  # the user approved
        tools.interaction.respond(request.id, decision)

    return seen, host


def test_an_approved_plan_switches_to_auto_inside_the_turn_and_is_implemented(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def script(entry: ModelEntry, history: Any, schemas: list[dict]) -> Any:
        offered = names(schemas)
        paired = results(history)
        if not paired:
            assert "Write" not in offered and PLAN_TOOL in offered
            assert history[0]["content"].endswith(PLAN_MODE_DIRECTIVE)  # Plan, until approved
            return [ToolCall("p1", PLAN_TOOL, PLAN_ARGS)]
        assert paired["p1"]["data"]["decision"] == "execute"
        assert "implement the plan now" in paired["p1"]["data"]["note"]
        # Auto from here on in the same turn: full tools, no Plan tools, no directive.
        assert offered == INTERACTIVE_ROOT
        assert PLAN_MODE_DIRECTIVE not in history[0]["content"]
        if "w1" not in paired:
            return [ToolCall("w1", "Write", {"file_path": "out.txt", "content": "done\n"})]
        assert paired["w1"]["ok"] is True
        return "implemented"

    install_adapter(monkeypatch, script)
    tools = AgentTools(tmp_path, config_dir=tmp_path / "config")
    session = AgentSession(ENTRY, tools, primer=tools.primer())
    seen, host = handoff_host(tools, session, {"decision": "execute"})
    tools.interaction.bind(host)
    session.set_mode(PLAN)  # the chat's entry point: tools and primer together
    events = turn(session)
    assert isinstance(events[-1], TurnFinished) and events[-1].reply == "implemented"
    assert (tmp_path / "out.txt").read_text(encoding="utf-8") == "done\n"
    assert [change.path for change in events[-1].files] == ["out.txt"]
    assert tools.mode == session.mode == AUTO and tools.interaction.pending is None
    assert len(seen) == 1 and seen[0].plan == PLAN_ARGS["plan"]
    assert seen[0].suggested_path == "docs/plans/cache.md"


def test_an_implemented_plan_leaves_no_plan_file_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An approved plan is implemented, never also saved (GitHub #22).

    The user's request names a path to save the plan to and so does the
    SubmitPlan call. ``execute`` means the other alternative, and the result
    has to say so: it names the choice, carries no path to write to and
    keeps the plan text out of the workspace. Snow itself creates nothing at
    the suggested path, so the turn ends with the plan's changes alone.
    """
    (tmp_path / "app.ini").write_text("banner=old\n", encoding="utf-8")

    def script(entry: ModelEntry, history: Any, schemas: list[dict]) -> Any:
        paired = results(history)
        if not paired:
            return [
                ToolCall(
                    "p1",
                    PLAN_TOOL,
                    {
                        "plan": "# Banner\nSet `banner=spring` in app.ini.",
                        "suggested_path": "plans/banner.md",
                    },
                )
            ]
        data = paired["p1"]["data"]
        note = data["note"]
        assert data["decision"] == "execute" and "path" not in data
        assert "chose to implement it, not to save it as a file" in note
        assert "do not write the plan text to any file" in note
        if "e1" not in paired:
            return [
                ToolCall(
                    "e1",
                    "Edit",
                    {
                        "file_path": "app.ini",
                        "old_string": "banner=old",
                        "new_string": "banner=spring",
                    },
                )
            ]
        assert paired["e1"]["ok"] is True
        return "banner is spring"

    install_adapter(monkeypatch, script)
    tools = AgentTools(tmp_path, config_dir=tmp_path / "config")
    session = AgentSession(ENTRY, tools, primer=tools.primer())
    _seen, host = handoff_host(tools, session, {"decision": "execute"})
    tools.interaction.bind(host)
    session.set_mode(PLAN)  # the chat's entry point: tools and primer together
    events = turn(session, "Save the plan to plans/banner.md and change app.ini")
    assert isinstance(events[-1], TurnFinished) and events[-1].reply == "banner is spring"
    assert (tmp_path / "app.ini").read_text(encoding="utf-8") == "banner=spring\n"
    assert not (tmp_path / "plans").exists()
    assert [change.path for change in events[-1].files] == ["app.ini"]
    assert tools.mode == session.mode == AUTO


def test_saving_the_plan_hands_off_with_the_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def script(entry: ModelEntry, history: Any, schemas: list[dict]) -> Any:
        paired = results(history)
        if not paired:
            return [ToolCall("p1", PLAN_TOOL, PLAN_ARGS)]
        data = paired["p1"]["data"]
        assert data["decision"] == "save" and data["path"] == "docs/plan.md"
        assert "Write the plan to docs/plan.md" in data["note"]
        if "w1" not in paired:
            return [
                ToolCall(
                    "w1", "Write", {"file_path": "docs/plan.md", "content": "# Cache plan"}
                )
            ]
        assert paired["w1"]["ok"] is True
        return "saved"

    install_adapter(monkeypatch, script)
    (tmp_path / "docs").mkdir()  # Write needs an existing parent directory
    tools = AgentTools(tmp_path, config_dir=tmp_path / "config")
    session = AgentSession(ENTRY, tools, primer=tools.primer())
    _seen, host = handoff_host(tools, session, {"decision": "save", "path": "docs/plan.md"})
    tools.interaction.bind(host)
    session.set_mode(PLAN)  # the chat's entry point: tools and primer together
    events = turn(session)
    assert isinstance(events[-1], TurnFinished) and events[-1].reply == "saved"
    assert (tmp_path / "docs" / "plan.md").exists() and tools.mode == AUTO


@pytest.mark.parametrize("feedback", ["Use Redis instead.", None])
def test_staying_in_plan_keeps_the_mode_and_returns_the_feedback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, feedback: str | None
) -> None:
    def script(entry: ModelEntry, history: Any, schemas: list[dict]) -> Any:
        paired = results(history)
        if not paired:
            return [ToolCall("p1", PLAN_TOOL, PLAN_ARGS)]
        data = paired["p1"]["data"]
        assert data["decision"] == "revise"
        assert ("Write" in names(schemas)) is False and QUESTION_TOOL in names(schemas)
        assert history[0]["content"].endswith(PLAN_MODE_DIRECTIVE)
        return "revised" if feedback else "waiting for your notes"

    install_adapter(monkeypatch, script)
    tools = AgentTools(tmp_path, config_dir=tmp_path / "config")
    session = AgentSession(ENTRY, tools, primer=tools.primer())
    decision = {"decision": "revise", "feedback": feedback} if feedback else {"decision": "revise"}
    _seen, host = handoff_host(tools, session, decision)
    tools.interaction.bind(host)
    session.set_mode(PLAN)  # the chat's entry point: tools and primer together
    events = turn(session)
    assert isinstance(events[-1], TurnFinished)
    assert tools.mode == PLAN
    paired = outcomes(events)
    data = paired["p1"]["data"]
    if feedback:
        assert data["feedback"] == feedback and "asks for changes" in data["note"]
    else:
        assert "feedback" not in data and "without comments" in data["note"]


def test_a_failed_turn_after_the_handoff_restores_history_with_the_current_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def script(entry: ModelEntry, history: Any, schemas: list[dict]) -> Any:
        if not results(history):
            return [ToolCall("p1", PLAN_TOOL, PLAN_ARGS)]
        raise SnowError("model_request_failed", "endpoint exploded")

    install_adapter(monkeypatch, script)
    tools = AgentTools(tmp_path, config_dir=tmp_path / "config")
    session = AgentSession(ENTRY, tools, primer=tools.primer())
    _seen, host = handoff_host(tools, session, {"decision": "execute"})
    tools.interaction.bind(host)
    session.set_mode(PLAN)  # the chat's entry point: tools and primer together
    events = turn(session)
    assert isinstance(events[-1], TurnFailed) and events[-1].code == "model_request_failed"
    assert len(session.history) == 1  # the pre-turn snapshot: the primer alone
    # The restored head states the mode the tool set is really in.
    assert session.history[0]["content"] == tools.primer()
    assert tools.mode == session.mode == AUTO
    assert names(session._schemas()) == INTERACTIVE_ROOT


def test_quota_pause_after_handoff_without_base_primer_keeps_the_entire_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def script(entry, history, schemas):
        if not results(history):
            return [ToolCall("p1", PLAN_TOOL, PLAN_ARGS)]
        if len(requests) == 2:
            raise ModelLimitError(LimitSignal("budget"), entry, 429)
        return "done"

    requests = install_adapter(monkeypatch, script)
    tools = AgentTools(tmp_path, config_dir=tmp_path / "config")
    session = AgentSession(ENTRY, tools)
    _, host = handoff_host(tools, session, {"decision": "execute"})
    tools.interaction.bind(host)
    session.set_mode(PLAN)
    saved = []

    async def drive(pending=None):
        stream = session.run_turn("task", "key", pending=pending, save_recovery=saved.append)
        return [event async for event in stream]

    paused = asyncio.run(drive())
    assert isinstance(paused[-1], TurnFailed) and paused[-1].code == "model_quota_exhausted"
    assert session.mode == AUTO and session.history == ()
    first, second = requests
    assert [m["content"] for m in first[0]] == [PLAN_MODE_DIRECTIVE, "task"]
    assert PLAN_TOOL in names(first[1]) and PLAN_TOOL not in names(second[1])
    assert saved[-1].messages == second[0]
    assert [m.role for m in second[0]] == ["user", "assistant", "tool"]
    session.inbox.enqueue("continue", delivery="steer")
    resumed = asyncio.run(drive(saved[-1]))
    assert isinstance(resumed[-1], TurnFinished) and len(requests) == 3
    last = requests[-1][0]
    assert last[:-1] == second[0] and last[-1]["content"] == "continue"
    assert last == session.conversation_history[:-1]


# ---- the channel on its own --------------------------------------------------------


def test_the_channel_parks_one_request_and_refuses_without_a_host() -> None:
    channel = InteractionChannel()
    with pytest.raises(InteractionUnavailable):
        channel.wait(QUESTION_TOOL, questions=())
    assert channel.pending is None
    seen: list[Any] = []
    channel.bind(seen.append)
    assert channel.attached
    parked = threading.Event()
    answers: list[Any] = []

    def tool_thread() -> None:
        parked.set()
        answers.append(channel.wait(PLAN_TOOL, plan="# P", suggested_path="p.md"))

    worker = threading.Thread(target=tool_thread, daemon=True)
    worker.start()
    assert parked.wait(5)
    wait_until(lambda: channel.pending is not None)
    request = channel.pending
    assert request is not None and request.id == 1 and request.plan == "# P"
    assert channel.respond(request.id + 1, {}) is False  # not this request
    assert channel.respond(request.id, {"decision": "execute"}) is True
    worker.join(5)
    assert answers == [{"decision": "execute"}] and channel.pending is None

    # A dead host never parks the tool; cancel frees a parked one with no answer.
    def dead_host(request: Any) -> None:
        raise RuntimeError("host gone")

    channel.bind(dead_host)
    with pytest.raises(InteractionUnavailable):
        channel.wait(QUESTION_TOOL, questions=())
    assert channel.pending is None
    channel.bind(seen.append)
    threading.Thread(
        target=lambda: answers.append(channel.wait(QUESTION_TOOL, questions=())), daemon=True
    ).start()
    wait_until(lambda: channel.pending is not None)
    assert channel.cancel() is True and channel.cancel() is False
    wait_until(lambda: len(answers) == 2)
    assert answers[-1] is None
    channel.unbind(dead_host)  # not the bound host: nothing changes
    assert channel.attached
    channel.unbind(seen.append)
    assert not channel.attached
