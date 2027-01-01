"""Chat companion Buddies: toggling through /buddy and draft handling."""

import asyncio
import json
from dataclasses import replace

import pytest
import yaml
from tests._agent_tui_harness import (
    FakeTuiSession,
    WaitCancel,
    focus_and_enter,
    isolated_models_path,
    make_entries,
    make_grouped_app,
    make_grouped_entries,
    pick_highlighted,
    screen_query,
    transcript,
    wait_until,
)
from textual.widgets import OptionList, Static

from _platform_checks import assert_private
from snow_agent.core.agent_buddies import (
    DEFAULT_ACTIVATION_PROMPT,
    buddies_path,
    buddy_thinking,
    default_buddy,
    load_active_buddies,
    load_buddies,
    manage_buddies,
    save_active_buddies,
    set_buddy_model,
)
from snow_agent.core.agent_decisions import (
    DecisionKey,
    DecisionModel,
    decision_path,
    load_decision_model,
    save_decision_model,
)
from snow_agent.core.agent_events import TurnFinished
from snow_agent.core.agent_models import ThinkingChoice, thinking_choices
from snow_agent.core.agent_tools import WorkspaceTools
from snow_agent.core.errors import SnowError
from snow_agent.entrypoints.agent_tui.pickers import FOLLOW_CHAT_ID
from snow_agent.entrypoints.tui import AgentTuiApp


def _app(tmp_path, *, config_path=None, buddy_turns=None):
    entry, _ = make_entries(tmp_path)
    sessions = []

    def factory(entry, tools, **kwargs):
        turns = [[TurnFinished("reply", ())]]
        if sessions and buddy_turns is not None:
            turns = buddy_turns
        session = FakeTuiSession(entry, turns)
        sessions.append(session)
        return session

    app = AgentTuiApp(
        entries=(entry,),
        entry=entry,
        tools=WorkspaceTools(tmp_path),
        session_factory=factory,
        config_path=config_path,
    )
    return app, sessions


def test_buddy_commands_clear_the_draft(tmp_path, snow_config):
    app, sessions = _app(tmp_path)

    async def scenario():
        async with app.run_test(size=(96, 30)) as pilot:
            app._input.set_draft("/ask anything")
            await pilot.press("enter")
            await wait_until(lambda: "No active Buddy" in transcript(app), pilot)
            assert app._input.text == ""
            app._input.set_draft("/buddy")
            await pilot.press("enter")
            await wait_until(lambda: "mentor enabled" in transcript(app), pilot)
            assert "auto via Buddy model" in transcript(app)
            assert app._input.text == ""
            assert "mentor" in app._active_buddies
            for command in ("/ask", "/ask mentor"):
                app.execute_command(command)
                assert "Usage: /ask mentor <question>" in transcript(app)
                assert not app._side.active
            app._input.set_draft("/buddy mentor")
            await pilot.press("enter")
            await wait_until(lambda: "mentor disabled" in transcript(app), pilot)
            assert app._input.text == ""
            assert not app._active_buddies
            app._input.set_draft("/buddy nobody")
            await pilot.press("enter")
            await wait_until(lambda: "No configured Buddy" in transcript(app), pilot)
            assert app._input.text == ""
            assert sessions[0].turn_texts == []

    asyncio.run(scenario())


def test_buddy_activation_and_decision_model_configuration(snow_config):
    mentor = default_buddy()
    assert mentor.activation_prompt == DEFAULT_ACTIVATION_PROMPT
    assert "complex interactions" in mentor.activation_prompt
    assert "long or dense" in mentor.activation_prompt
    assert "first principles" in mentor.activation_prompt
    assert "plain language" in mentor.activation_prompt
    assert "first principles" in mentor.prompt
    assert "```mermaid" in mentor.prompt
    assert mentor.tools == ("Glob", "Grep", "Read")
    assert "Never modify files" not in mentor.prompt

    manage_buddies(
        "add", name="helper", prompt="Explain the answer.",
        activation_prompt="Enter when an explanation is needed.",
        tools=("Read", "Write"),
    )
    helper = next(item for item in load_buddies() if item.name == "helper")
    assert helper.activation_prompt == "Enter when an explanation is needed."
    assert helper.tools == ("Read", "Write")

    choice = DecisionModel("opencode-go", "jev-1.16", DecisionKey("private-test-key"))
    save_decision_model(choice)
    assert load_decision_model() == choice
    assert_private(decision_path(), 0o600)


def test_cli_activation_compatibility_and_update(snow_config, capsys):
    import yaml

    from snow_agent.cli.app import run_cli
    from snow_agent.core.agent_buddies import buddies_path

    snow_config.mkdir(exist_ok=True)
    row = dict(name="mentor", prompt="original", tools=["Read"], on_main_reply=True,
               color="#123456", model=None)
    buddies_path().write_text(yaml.safe_dump({"buddies": [row]}))
    assert load_buddies()[0].activation_prompt == DEFAULT_ACTIVATION_PROMPT
    assert run_cli(["agent", "buddies", "update", "mentor", "--activation-prompt",
                    "Trigger only on request", "--json"]) == 0
    saved = json.loads(capsys.readouterr().out)["buddy"]
    assert saved == dict(row, activation_prompt="Trigger only on request", thinking=None)
    assert manage_buddies("update", name="mentor", prompt="changed")["buddy"]["activation_prompt"] == saved["activation_prompt"]
    assert run_cli(["agent", "buddies", "add", "another", "--prompt", "Respond",
                    "--activation-prompt", "  ", "--json"]) != 0
    assert len(load_buddies()) == 1


@pytest.mark.parametrize("use_decision", [True, False])
def test_buddy_gate_and_manual_question(tmp_path, snow_config, monkeypatch, use_decision):
    from snow_agent.core.agent_runtime import buddy_gate
    main, other = make_entries(tmp_path)
    decision = DecisionModel("opencode-go", "jev-1.16", DecisionKey("private-test-key"))
    calls, sessions = [], []
    release = asyncio.Event()

    async def score(instructions, state):
        calls.append({"instructions": instructions, "state": state})
        if len(calls) == 2:
            await release.wait()
            return 0.6
        return 0.59

    async def ask(choice, entries, **kwargs):
        assert choice == decision and kwargs["question"] == "enter"
        return await score(kwargs["instructions"], kwargs["state"])

    async def ask_llm(model, thinking, instructions, evidence):
        assert model == main and thinking is None
        return await score(instructions, evidence)

    if use_decision:
        save_decision_model(decision)
        monkeypatch.setattr(buddy_gate, "ask_probability", ask)
    else:
        monkeypatch.setattr(buddy_gate, "_llm_probability", ask_llm)

    def factory(entry, tools, **kwargs):
        explanation = "extra detail\n\n```mermaid\nflowchart LR\n A --> B\n```"
        replies = ["already clear", "second reply"] if not sessions else [explanation, "manual answer"]
        session = FakeTuiSession(entry, [[TurnFinished(text, ())] for text in replies])
        sessions.append((session, tools, kwargs))
        return session

    from snow_agent.core.agent_models import ModelsConfig
    from snow_agent.core.agent_sessions import open_or_resume_session

    config = ModelsConfig((main, other), main.id, tmp_path / "models.yaml")
    opened = open_or_resume_session(
        config=config, model_id=None, cwd=str(tmp_path), session_id=None,
        continue_latest=False, mode="chat",
    )
    app = AgentTuiApp(entries=config.entries, entry=main, tools=WorkspaceTools(tmp_path),
                      session_factory=factory, workspace=tmp_path, persistence=opened.controller)

    async def scenario():
        async with app.run_test(size=(96, 30)) as pilot:
            for text in ("/buddy", "one", "two"):
                app._input.set_draft(text)
                await pilot.press("enter")
                if text == "one":
                    await wait_until(lambda: len(calls) == 1, pilot)
                    await pilot.pause()
                    assert not app._side.active and len(sessions) == 1
            await wait_until(lambda: len(calls) == 2, pilot)
            assert DEFAULT_ACTIVATION_PROMPT in calls[-1]["instructions"]
            assert json.loads(calls[-1]["state"]) == {"user": "two", "assistant": "second reply"}
            app._input.set_draft("keep typing")
            release.set()
            await wait_until(lambda: "extra detail" in transcript(app), pilot)
            assert "Mermaid ↗" in transcript(app)
            page, = (snow_config / "diagrams").glob("*.html")
            assert "A --&gt; B" in page.read_text()
            assert app._input.text == "keep typing"
            session, tools, kwargs = sessions[1]
            assert session.entry == main and kwargs["system_prompt"] == default_buddy().prompt
            assert tools.allows("Read") and not tools.allows("Write")
            assert "second reply" in session.turn_texts[0] and "already clear" not in session.turn_texts[0]
            assert '"user": "two"' in session.turn_texts[0]
            assert "second reply" not in kwargs["primer"]
            app._input.set_draft("/ask tell me")
            await pilot.press("enter")
            await wait_until(lambda: "manual answer" in transcript(app), pilot)
            assert len(calls) == 2 and len(sessions) == 2
            assert session.turn_texts[-1].startswith("tell me")

    asyncio.run(scenario())


def test_buddy_explicit_model_and_cancel_pending_decision(tmp_path, snow_config, monkeypatch):
    from snow_agent.core.agent_runtime import (
        INTERACTIVE_CAPABILITIES,
        AgentRuntime,
        RuntimeSpec,
        TurnCommitted,
        buddy_gate,
    )

    main, other = make_entries(tmp_path)
    buddy = replace(default_buddy(), model=other.id, tools=("Write",), prompt="Custom role")
    started, cancelled = asyncio.Event(), asyncio.Event()
    seen = []

    async def delayed(*args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(buddy_gate, "_llm_probability", delayed)

    def factory(entry, tools, **kwargs):
        seen.append((entry, tools, kwargs))
        return FakeTuiSession(entry, [[TurnFinished("done", ())]])

    async def scenario():
        runtime = AgentRuntime.open(RuntimeSpec(
            capabilities=INTERACTIVE_CAPABILITIES, use_persistence=False, entry=main,
            entries=(main, other), tools=WorkspaceTools(tmp_path), session_factory=factory,
        ))
        try:
            turn = TurnCommitted(runtime.session_id, 1, 1, "input", "reply", (), False, "user")
            runtime.follow_buddy(buddy, turn, lambda *_: seen.append("stale"))
            await asyncio.wait_for(started.wait(), 2)
            await runtime.close_buddy(buddy.name)
            await asyncio.wait_for(cancelled.wait(), 2)
            outcome = await runtime.ask_buddy(buddy, "question", lambda _: None)
            assert outcome.ok and len(seen) == 2
            entry, tools, kwargs = seen[-1]
            assert entry == other and kwargs["system_prompt"] == "Custom role"
            assert tools.allows("Write") and not tools.allows("Read")
        finally:
            await runtime.close()

    asyncio.run(scenario())


def test_buddy_llm_admission_without_decision_and_on_quota(tmp_path, snow_config, monkeypatch):
    from unittest.mock import Mock

    import httpx2

    from snow_agent.core.agent_runtime import TurnCommitted, buddy_gate
    from snow_agent.core.logutil import get_logger, log_event

    main, other = make_grouped_entries(tmp_path)
    other = replace(
        other, api_key="buddy-key", base_url="https://opencode.ai/inference/go/openai/v1",
        headers={"X-OpenCode-Session": "shared", "x-api-key": "{api_key}"},
    )
    buddy = replace(default_buddy(), model=other.id, thinking="high", tools=("Write",))
    turn = TurnCommitted(None, 1, 1, "question", "reply fake-tui-key", (), False, "user")
    decision = DecisionModel("opencode-go", "jev-1.16", DecisionKey("decision-key"))
    limited = [
        (402, b"payment required"),
        (429, b"slow down"),
        (403, b'{"error":{"code":"insufficient_quota"}}'),
        (403, b'{"error":{"type":"InsufficientBalanceError"}}'),
        (200, b'{"error":{"type":"out_of_credits"}}'),
    ]
    no_fallback = [
        (200, b'{"answers":{"enter":{"type":"noul","noul":0.59}}}'),
        (401, b"bad key"),
        (503, b"offline"),
    ]
    decisions = iter(limited + no_fallback)
    requests, checks = [], []

    async def send(client, request, **kwargs):
        if request.url.path.endswith("/systemone"):
            checks.append(request)
            status, data = next(decisions)
            return httpx2.Response(status, content=data, request=request)
        requests.append(request)
        chunk = {"choices": [{"index": 0, "delta": {"content": "0.6"}, "finish_reason": "stop"}]}
        return httpx2.Response(
            200, request=request, headers={"content-type": "text/event-stream"},
            content=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode(),
        )

    monkeypatch.setattr(httpx2.AsyncClient, "send", send)
    logged = Mock()
    monkeypatch.setattr(get_logger(), "info", logged)

    async def scenario():
        async def admit():
            return await buddy_gate.admitted_exchange(buddy, main, (main, other), turn)

        expected = {"user": "question", "assistant": "reply [redacted]"}
        assert json.loads(await admit()) == expected
        assert len(requests) == 1 and not checks and not decision_path().exists()
        save_decision_model(decision)
        for _ in limited:
            assert json.loads(await admit()) == expected
        for _ in no_fallback:
            assert await admit() is None
        assert len(checks) == len(limited) + len(no_fallback)
        assert len(requests) == 1 + len(limited)
        logged.assert_not_called()
        log_event("unrelated_chat")
        logged.assert_called_once()
        assert load_decision_model() == decision
        ids = [req.headers["x-opencode-session"] for req in checks + requests]
        assert len(set(ids)) == len(ids) and all(ids)
        assert all("shared" not in sid for sid in ids)
        assert other.headers["X-OpenCode-Session"] == "shared"
        for request in requests:
            assert str(request.url) == other.base_url + "/chat/completions"
            assert request.headers["authorization"] == "Bearer buddy-key"
            assert request.headers["x-api-key"] == "buddy-key"
            body = json.loads(request.content)
            assert body["model"] == other.model and body["reasoning_effort"] == "high"
            assert "tools" not in body
            system, user = body["messages"]
            assert system["role"] == "system" and buddy.activation_prompt in system["content"]
            assert buddy.prompt not in system["content"]
            assert user["role"] == "user" and json.loads(user["content"]) == expected
            assert user["content"] == json.loads(checks[0].content)["state"]

    asyncio.run(scenario())


def test_buddy_llm_admission_follows_chat_and_requires_valid_probability(
    tmp_path, snow_config, monkeypatch,
):
    from snow_agent.core.agent_runtime import TurnCommitted, buddy_gate
    from test_agent_runtime import _reply, _ScriptedAdapter, _tool_call

    _, main = make_grouped_entries(tmp_path)
    high = buddy_thinking(main, "high")
    turn = TurnCommitted(None, 1, 1, "question", "reply", (), False, "user")
    steps = [
        _reply("1"), _reply("0.59"), _reply("true"), _reply('"1"'), _reply("NaN"),
        _reply("1.01"), _reply("yes"), _reply("1")[:-1], _tool_call("c", "Read", {}),
        SnowError("model_quota_exhausted", "exhausted"),
    ]
    seen = []

    class Adapter(_ScriptedAdapter):
        async def stream(self, history, tools, api_key, *, thinking):
            seen.append(thinking)
            async for event in super().stream(history, tools, api_key, thinking=thinking):
                yield event

    adapter = Adapter(steps)

    def build(model, session_id):
        assert model == main and session_id
        return adapter

    monkeypatch.setattr(buddy_gate, "build_adapter", build)

    async def scenario():
        async def admit(buddy):
            return await buddy_gate.admitted_exchange(buddy, main, (main,), turn, high)

        assert await admit(default_buddy())
        for _ in steps[1:]:
            assert await admit(default_buddy()) is None
        assert await admit(replace(default_buddy(), model="missing")) is None
        assert seen == [high] * len(steps)

    asyncio.run(scenario())


def test_decision_provider_is_private_and_invalid_answers_stay_silent(
    tmp_path, snow_config, monkeypatch,
):
    import httpx2

    from snow_agent.core.agent_runtime import TurnCommitted, buddy_gate

    main, _ = make_entries(tmp_path)
    turn = TurnCommitted(None, 1, 1, "question", "reply fake-tui-key", (), False, "user")
    calls = []
    replies = iter([
        b'{"answers":{"enter":{"type":"noul","noul":0.95}},"usage":{}}',
        b'{"enter":true}', b'yes', b'{}',
        b'{"answers":{"enter":{"type":"noul","noul":true}}}',
        b'{"answers":{"enter":{"type":"noul","noul":"1"}}}',
        b'{"answers":{"enter":{"type":"noul","noul":1.01}}}',
        b'{"answers":{"enter":{"type":"noul","noul":0,"noul":1}}}',
        b'{"answers":{"enter":{"type":"choice","noul":1}}}',
        b'{"answers":{"enter":{"type":"noul","noul":1},"other":{}}}',
    ])

    async def send(client, request, **kwargs):
        calls.append(request)
        return httpx2.Response(200, content=next(replies), request=request)

    monkeypatch.setattr(httpx2.AsyncClient, "send", send)

    async def scenario():
        buddy = default_buddy()

        async def admit():
            return await buddy_gate.admitted_exchange(buddy, main, (main,), turn)

        snow_config.mkdir(exist_ok=True)
        decision_path().write_text(f"decision_model:\n  model: {main.id}\n")
        assert await admit() is None
        decision_path().write_text("bad: [")
        assert await admit() is None
        assert not calls
        with pytest.raises(SnowError, match="config_invalid"):
            save_decision_model(DecisionModel("opencode-go", "jev-1.14", DecisionKey("private-key")))
        assert decision_path().read_text() == "bad: ["
        decision_path().write_text("web_search: {providers: []}")

        save_decision_model(DecisionModel("opencode-go", "jev-1.14", DecisionKey("private-key")))
        evidence = await admit()
        assert evidence and "[redacted]" in evidence and "fake-tui-key" not in evidence
        request, = calls
        assert request.method == "POST"
        assert str(request.url) == "https://opencode.ai/inference/go/systemone/v1/systemone"
        assert request.headers["authorization"] == "Bearer private-key"
        assert request.headers["x-opencode-session"]
        body = json.loads(request.content)
        assert body.keys() == {"model", "state", "questions"}
        assert body["model"] == "jev-1.14"
        assert json.loads(body["state"]) == json.loads(evidence)
        assert json.loads(evidence)["user"] == "question"
        question = body["questions"]["enter"]
        assert question["type"] == "noul"
        assert buddy.activation_prompt in question["instructions"]
        assert buddy.prompt not in question["instructions"]
        for _ in range(9):
            assert await admit() is None
        assert len(calls) == 10

    asyncio.run(scenario())


def test_workspace_state_is_private_and_merges_concurrent_toggles(tmp_path, snow_config):
    manage_buddies("add", name="Helper", tools=("Write",))
    other = tmp_path / "other"
    other.mkdir()
    save_active_buddies(other, {"HELPER", "unknown"})
    models = tmp_path / "models.yaml"
    app, _ = _app(tmp_path, config_path=models)

    async def scenario():
        async with app.run_test() as pilot:
            assert not app._active_buddies
            # Another chat changed the same workspace after this one opened.
            save_active_buddies(tmp_path, {"Helper"})
            app.execute_command("/buddy")
            assert load_active_buddies(tmp_path) == {"helper", "mentor"}
            assert not (tmp_path / "buddy_state.yaml").exists()
            assert_private((snow_config / "buddy_state.yaml"), 0o600)
            app.execute_command("/new")
            await wait_until(lambda: app._active_buddies == {"helper", "mentor"}, pilot)
            save_active_buddies(tmp_path, {"mentor"})
            app.execute_command("/buddy mentor")
            assert not load_active_buddies(tmp_path)
            await app._chat.runtime.switch_to_new(workspace=other)
            assert app._active_buddies == {"helper"}
            await app._chat.runtime.switch_to_new(workspace=tmp_path)
            assert not app._active_buddies

    asyncio.run(scenario())


def test_bad_state_does_not_break_chat_or_overwrite_other_workspaces(tmp_path, snow_config):
    snow_config.mkdir(exist_ok=True)
    state = snow_config / "buddy_state.yaml"
    state.write_bytes(b"\xff")
    app, _ = _app(tmp_path)

    async def scenario():
        async with app.run_test():
            assert not app._active_buddies
            for content in (b"\xff", b"workspaces: [invalid]", b"workspaces: ["):
                state.write_bytes(content)
                app.execute_command("/buddy")
                assert not app._active_buddies
                assert "Cannot save Buddy state" in transcript(app)
                assert state.read_bytes() == content

    asyncio.run(scenario())


def test_buddy_stop_and_switch_wait_for_child_cleanup(tmp_path, snow_config):
    app, sessions = _app(tmp_path, buddy_turns=[[WaitCancel()]])

    async def scenario():
        async with app.run_test() as pilot:
            app.execute_command("/buddy")
            for index, action in enumerate(("stop", "new"), 1):
                app.execute_command("/ask wait for me")
                await wait_until(
                    lambda i=index: len(sessions) > i and sessions[i].running, pilot
                )
                if action == "stop":
                    app._input.set_draft("keep my draft")
                    await pilot.press("ctrl+c")
                    assert app._input.text == "keep my draft"
                else:
                    app.execute_command("/new")
                await wait_until(lambda: not app._side.active and not app.turn_running, pilot)
                assert sessions[index].cancel_requested and not sessions[index].running
                assert not sessions[0].cancel_requested
                assert app._active_buddies == {"mentor"}

    asyncio.run(scenario())


def test_buddy_terminal_errors_hide_tool_and_file_details(tmp_path, snow_config):
    from snow_agent.core.agent_events import TextDelta, ThinkingDelta, TurnCancelled, TurnFailed
    from snow_agent.core.agent_workspace_changes import FileChange

    files = (FileChange("hidden.txt", "created"),)
    app, _ = _app(tmp_path, buddy_turns=[
        [
            ThinkingDelta("secret thought"), TextDelta("narration"),
            TurnFailed("test", "buddy failed", (), files),
        ],
        [TurnCancelled(files)],
    ])

    async def scenario():
        async with app.run_test() as pilot:
            app.execute_command("/buddy")
            for text in ("buddy failed", "turn cancelled."):
                app.execute_command("/ask question text")
                await wait_until(lambda expected=text: expected in transcript(app), pilot)
            await pilot.press("ctrl+o")
            rendered = transcript(app)
            for hidden in ("hidden.txt", "question text", "secret thought", "narration"):
                assert hidden not in rendered

    asyncio.run(scenario())


def test_buddy_status_line_shows_phase_and_time_only(tmp_path, snow_config):
    from datetime import datetime, timezone

    from snow_agent.core.agent_events import (
        ModelRecoveryWait,
        TextDelta,
        ThinkingDelta,
        ToolCallFinished,
        ToolCallStarted,
    )
    from snow_agent.core.agent_recovery import Recovery

    gates = [asyncio.Event() for _ in range(4)]
    retry_at = datetime(2026, 12, 21, 12, 3, 45, tzinfo=timezone.utc).timestamp()
    app, _ = _app(
        tmp_path,
        buddy_turns=[[
            ThinkingDelta("secret thought"), gates[0],
            ToolCallStarted("Read", "c1", {"path": "hidden.txt"}), gates[1],
            ToolCallFinished("Read", "c1", True), TextDelta("narration"), gates[2],
            ModelRecoveryWait(Recovery(kind="minute", retry_at=retry_at)), gates[3],
            ModelRecoveryWait(None),
            TurnFinished("final answer", ()),
        ]],
    )
    now = [100.0]
    app._side._clock = lambda: now[0]

    def status() -> list[str]:
        # Rows of the live side view; none of them ever joins the transcript.
        return [row.rstrip() for row in app._side.view.content.plain.splitlines()]

    def line() -> str:
        return (status() or [""])[-1]

    async def scenario():
        async with app.run_test(size=(96, 30)) as pilot:
            # A failed step must still let the scripted turn drain before the app closes.
            try:
                app.execute_command("/buddy")
                app.execute_command("/ask explain")
                await wait_until(lambda: "thinking" in line(), pilot)
                assert status() == ["✦ mentor", "│   ⠋ 0ms · thinking"]
                now[0] += 14.2
                await wait_until(lambda: "14.2s" in line(), pilot)
                for gate, phase in ((gates[0], "reading"), (gates[1], "answering")):
                    gate.set()
                    await wait_until(lambda phase=phase: line().endswith(f"14.2s · {phase}"), pilot)
                    assert "hidden.txt" not in line()
                gates[2].set()
                await wait_until(lambda: "retry at 2026-12-21T12:03:45Z" in line(), pilot)
                assert "rate limit" in line()
                gates[3].set()
                await wait_until(lambda: "final answer" in transcript(app), pilot)
                assert not app._side.active and not app._side.view.display
                rendered = transcript(app)
                for hidden in ("hidden.txt", "secret thought", "narration", "14.2s", "retry at"):
                    assert hidden not in rendered
            finally:
                for gate in gates:
                    gate.set()

    asyncio.run(scenario())


def test_model_buddy_sets_then_reverts_the_buddy_model(tmp_path, snow_config):
    """/model-buddy reuses the /model pickers and saves only the Buddy's choice."""
    first, second = make_grouped_entries(tmp_path)
    app = make_grouped_app(
        tmp_path, {first.id: FakeTuiSession(first, []), second.id: FakeTuiSession(second, [])},
        first, second,
    )
    models = (tmp_path / "models.yaml").read_bytes()

    async def scenario():
        async with app.run_test(size=(96, 26)) as pilot:
            async def open_picker():
                app._input.set_draft("/model-buddy")
                await pilot.press("enter")
                await wait_until(lambda: bool(screen_query(app, "#model-picker-options")), pilot)
                return app.screen.query_one("#model-picker-options", OptionList)

            async def open_thinking():
                await wait_until(lambda: bool(screen_query(app, "#thinking-picker-options")), pilot)
                thinking = app.screen.query_one("#thinking-picker-options", OptionList)
                await wait_until(lambda: thinking.has_focus, pilot)
                return thinking

            # One Buddy: no name step. The unset state leads the list and is Current.
            picker = await open_picker()
            assert not screen_query(app, "#buddy-picker-options")
            prompts = [str(option.prompt) for option in picker.options]
            assert prompts[0].startswith("❯ Follow current chat model (gpt-6-luna)")
            assert "Current" in prompts[0]
            assert picker.get_option_at_index(picker.highlighted).id == FOLLOW_CHAT_ID

            # Another model is confirmed through the thinking page on its starting level.
            await pilot.press("right", "right")
            assert [option.id for option in picker.options] == [second.id]
            assert "Current" not in str(picker.options[0].prompt)
            await pick_highlighted(pilot, picker)
            thinking = await open_thinking()
            assert thinking.highlighted == 0
            await pilot.press("enter")
            await wait_until(
                lambda: "✦ mentor now answers with zhipu/glm-4.7 (thinking: low)." in transcript(app),
                pilot,
            )
            mentor = load_buddies()[0]
            assert (mentor.model, mentor.thinking) == (second.id, "low")
            row, = yaml.safe_load(buddies_path().read_text(encoding="utf-8"))["buddies"]
            assert (row["name"], row["model"], row["thinking"]) == ("mentor", second.id, "low")
            assert row["tools"] == ["Glob", "Grep", "Read"]  # the rest of the mentor survived
            assert app._buddies[0] == mentor
            assert app.current_entry.id == first.id and app.current_thinking is None
            assert (tmp_path / "models.yaml").read_bytes() == models  # no chat default written
            assert app._input.has_focus and app._input.text == ""

            # /buddy reports the level; reopening marks the saved model Current and its level selected.
            app.execute_command("/buddy")
            assert "✦ mentor enabled (zhipu/glm-4.7 (thinking: low) · read-only" in transcript(app)
            picker = await open_picker()
            assert [option.id for option in picker.options] == [FOLLOW_CHAT_ID, second.id]
            prompts = [str(option.prompt) for option in picker.options]
            assert "Current" not in prompts[0] and "Current" in prompts[1]
            assert picker.get_option_at_index(picker.highlighted).id == second.id
            await pick_highlighted(pilot, picker)
            thinking = await open_thinking()
            assert thinking.highlighted == 0  # low, the saved level
            await pilot.press("down", "enter")
            await wait_until(
                lambda: "✦ mentor now answers with zhipu/glm-4.7 (thinking: high)." in transcript(app),
                pilot,
            )
            assert load_buddies()[0].thinking == "high"

            # The leading row returns the Buddy to the chat model; cancelling keeps everything.
            picker = await open_picker()
            await pilot.press("up", "enter")
            await wait_until(lambda: "✦ mentor follows the current chat model." in transcript(app), pilot)
            mentor = load_buddies()[0]
            assert mentor.model is None and mentor.thinking is None
            row, = yaml.safe_load(buddies_path().read_text(encoding="utf-8"))["buddies"]
            assert row["model"] is None and "thinking" not in row
            picker = await open_picker()
            assert picker.get_option_at_index(picker.highlighted).id == FOLLOW_CHAT_ID
            await pilot.press("escape")
            await wait_until(lambda: not screen_query(app, "#model-picker-options"), pilot)
            assert app._input.has_focus and load_buddies()[0].model is None

    asyncio.run(scenario())


def test_model_buddy_asks_for_the_name_with_several_buddies(tmp_path, snow_config):
    first, second = make_grouped_entries(tmp_path)
    manage_buddies("add", name="helper", prompt="Explain the answer.", tools=("Read",))
    app = make_grouped_app(
        tmp_path, {first.id: FakeTuiSession(first, []), second.id: FakeTuiSession(second, [])},
        first, second,
    )

    async def scenario():
        async with app.run_test(size=(96, 26)) as pilot:
            async def open_names():
                app._input.set_draft("/model-buddy")
                await pilot.press("enter")
                await wait_until(lambda: bool(screen_query(app, "#buddy-picker-options")), pilot)
                return app.screen.query_one("#buddy-picker-options", OptionList)

            # The menu and the help list both new commands beside /model and /connect.
            app._input.text = "/model"
            await pilot.pause()
            menu = str(app.query_one("#command-menu", Static).content)
            assert "/model [ID]" in menu and "/model-buddy [NAME]" in menu
            app.execute_command("/help")
            await wait_until(lambda: bool(screen_query(app, "#help-screen")), pilot)
            help_text = "\n".join(
                str(widget.content) for widget in app.screen.query_one("#help-screen").query(Static)
            )
            assert "/model-buddy [NAME]" in help_text and "/decision-model" in help_text
            await pilot.press("escape")
            await wait_until(lambda: len(app.screen_stack) == 1, pilot)

            app.execute_command("/buddy helper")  # the active Buddy is preselected
            names = await open_names()
            assert [option.id for option in names.options] == ["mentor", "helper"]
            assert all("follows current chat model" in str(o.prompt) for o in names.options)
            assert names.get_option_at_index(names.highlighted).id == "helper"
            assert str(app.screen.query_one("#buddy-picker-status", Static).content) == "2/2 · buddies"
            await pilot.press("escape")
            await wait_until(lambda: len(app.screen_stack) == 1, pilot)
            assert app._input.has_focus and not screen_query(app, "#model-picker-options")
            assert all(buddy.model is None for buddy in load_buddies())

            # Picking a name opens the model list for that Buddy; cancelling saves nothing.
            names = await open_names()
            await focus_and_enter(pilot, names)
            await wait_until(lambda: bool(screen_query(app, "#model-picker-options")), pilot)
            await pilot.press("escape")
            await wait_until(lambda: len(app.screen_stack) == 1, pilot)
            assert all(buddy.model is None for buddy in load_buddies())

            # A name argument skips the list; an unknown one reports the configured names.
            app.execute_command("/buddy mentor")
            app._input.set_draft("/model-buddy helper")
            await pilot.press("enter")
            await wait_until(lambda: bool(screen_query(app, "#model-picker-options")), pilot)
            assert not screen_query(app, "#buddy-picker-options")
            await pilot.press("right", "right", "enter")
            thinking = app.screen.query_one("#thinking-picker-options", OptionList)
            await focus_and_enter(pilot, thinking)
            await wait_until(
                lambda: "✦ helper now answers with zhipu/glm-4.7 (thinking: low)." in transcript(app),
                pilot,
            )
            helper = next(buddy for buddy in load_buddies() if buddy.name == "helper")
            assert (helper.model, helper.thinking, helper.tools, helper.prompt) == (
                second.id, "low", ("Read",), "Explain the answer.",
            )
            assert next(b for b in load_buddies() if b.name == "mentor").model is None
            names = await open_names()
            assert "follows current chat model" in str(names.options[0].prompt)
            assert "glm-4.7 · low" in str(names.options[1].prompt)
            await pilot.press("escape")
            await pilot.pause()
            app.execute_command("/model-buddy nobody")
            assert "No configured Buddy named 'nobody'. Available: mentor, helper." in transcript(app)

    asyncio.run(scenario())


def test_buddy_saved_level_drives_its_session_and_child_reuse(tmp_path, snow_config):
    from snow_agent.core.agent_runtime import INTERACTIVE_CAPABILITIES, AgentRuntime, RuntimeSpec

    first, second = make_grouped_entries(tmp_path)
    low = ThinkingChoice(label="thinking: low", kind="effort", effort="low")
    high = ThinkingChoice(label="thinking: high", kind="effort", effort="high")
    seen = []

    def factory(entry, tools, **kwargs):
        seen.append((entry, kwargs["thinking"]))
        return FakeTuiSession(entry, [[TurnFinished("done", ())] for _ in range(3)])

    async def scenario():
        runtime = AgentRuntime.open(RuntimeSpec(
            capabilities=INTERACTIVE_CAPABILITIES, use_persistence=False, entry=second,
            thinking=high, entries=(first, second), tools=WorkspaceTools(tmp_path),
            session_factory=factory,
        ))
        seen.clear()  # the main session came first; only Buddy sessions matter below

        async def ask(name, **fields):
            buddy = replace(default_buddy(), name=name, **fields)
            outcome = await runtime.ask_buddy(buddy, "q", lambda _: None)
            assert outcome.ok

        try:
            # A saved level beats the chat's on the same model; a second question reuses the child.
            await ask("low", model=second.id, thinking="low")
            await ask("low", model=second.id, thinking="low")
            assert seen == [(second, low)]
            # Without a saved level the Buddy shares the chat's intensity on the chat model,
            # as does a level the model no longer offers; following shares it too.
            await ask("high", model=second.id, thinking="high")
            await ask("unsaved", model=second.id)
            await ask("stale", model=second.id, thinking="ultra")
            await ask("follow")
            # A model without levels gets none even when the row names one.
            await ask("flat", model=first.id, thinking="high")
            assert seen[1:] == [(second, high), (second, high), (second, high), (second, high), (first, None)]
            # A changed level rebuilds the same Buddy's child on it.
            await ask("low", model=second.id, thinking="high")
            assert len(seen) == 7 and seen[-1] == (second, high)
        finally:
            await runtime.close()

    asyncio.run(scenario())


def test_buddy_model_and_level_are_validated_and_survive_cli_updates(tmp_path, snow_config, capsys):
    from snow_agent.cli.app import run_cli

    first, second = make_grouped_entries(tmp_path)
    snow_config.mkdir(exist_ok=True)
    (snow_config / first.api_key_path.name).write_bytes(first.api_key_path.read_bytes())
    isolated_models_path(snow_config, first, second)  # the default models.yaml
    high = next(c for c in thinking_choices(second) if c.effort == "high")
    assert buddy_thinking(second, "high") == high and buddy_thinking(second, "ultra") is None
    assert buddy_thinking(first, "high") is None

    # The chat's own entries decide; the mentor is written on its first override.
    saved = set_buddy_model("mentor", second.id, "high", entries=(first, second))
    assert (saved.model, saved.thinking, saved.tools) == (second.id, "high", ("Glob", "Grep", "Read"))
    for name, model, level in (
        ("mentor", "nope/model", None), ("mentor", second.id, "ultra"), ("nobody", second.id, None),
    ):
        with pytest.raises(SnowError) as rejected:
            set_buddy_model(name, model, level, entries=(first, second))
        assert rejected.value.code == ("buddy_not_found" if name == "nobody" else "invalid_arguments")
    assert load_buddies()[0].thinking == "high"  # a rejected change leaves the file alone
    set_buddy_model("mentor", None, entries=(first, second))
    assert load_buddies()[0].model is None

    # CLI updates keep the level with its model, drop it for another model and reject a bad one.
    manage_buddies("update", name="mentor", model=second.id, thinking="high")
    manage_buddies("update", name="mentor", prompt="changed")
    assert load_buddies()[0].thinking == "high"
    manage_buddies("update", name="mentor", model=first.id)
    assert load_buddies()[0].model == first.id and load_buddies()[0].thinking is None
    with pytest.raises(SnowError) as bad:
        manage_buddies("update", name="mentor", model=second.id, thinking="ultra")
    assert bad.value.code == "invalid_arguments" and load_buddies()[0].model == first.id
    manage_buddies("update", name="mentor", model=second.id, thinking="high")
    assert run_cli(["agent", "buddies", "show", "mentor"]) == 0
    assert f"mentor (config) · {second.id} · high" in capsys.readouterr().out

    # Hand-written rows: a numeric budget level reads as text, a non-text one fails the strict parser.
    budget = replace(second, id="zhipu/glm-budget", reasoning_options=({"type": "budget_tokens", "min": 2048},))
    row = {"name": "mentor", "prompt": "original", "tools": ["Read"], "on_main_reply": True,
           "color": "#123456", "model": budget.id, "thinking": 4096}
    buddies_path().write_text(yaml.safe_dump({"buddies": [row]}), encoding="utf-8")
    assert load_buddies()[0].thinking == "4096"
    assert buddy_thinking(budget, "4096").budget_tokens == 4096
    row["thinking"] = True
    buddies_path().write_text(yaml.safe_dump({"buddies": [row]}), encoding="utf-8")
    with pytest.raises(SnowError) as invalid:
        manage_buddies("list")
    assert invalid.value.code == "buddies_config_invalid"
    row.update(model=None, thinking="high")
    buddies_path().write_text(yaml.safe_dump({"buddies": [row]}), encoding="utf-8")
    assert load_buddies()[0].thinking is None  # a level without a model is dropped
