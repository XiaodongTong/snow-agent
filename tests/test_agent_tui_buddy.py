"""Chat companion Buddies: toggling through /buddy and draft handling."""

import asyncio
import json
from dataclasses import replace

from tests._agent_tui_harness import (
    FakeTuiSession,
    WaitCancel,
    make_entries,
    transcript,
    wait_until,
)

from snow_agent.core.agent_buddies import (
    DEFAULT_ACTIVATION_PROMPT,
    default_buddy,
    load_active_buddies,
    load_buddies,
    manage_buddies,
    save_active_buddies,
)
from snow_agent.core.agent_decisions import (
    DecisionKey,
    DecisionModel,
    decision_path,
    load_decision_model,
    save_decision_model,
)
from snow_agent.core.agent_events import TurnFinished
from snow_agent.core.agent_tools import WorkspaceTools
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
    assert decision_path().stat().st_mode & 0o777 == 0o600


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
    assert saved == dict(row, activation_prompt="Trigger only on request")
    assert manage_buddies("update", name="mentor", prompt="changed")["buddy"]["activation_prompt"] == saved["activation_prompt"]
    assert run_cli(["agent", "buddies", "add", "another", "--prompt", "Respond",
                    "--activation-prompt", "  ", "--json"]) != 0
    assert len(load_buddies()) == 1


def test_buddy_gate_and_manual_question(tmp_path, snow_config, monkeypatch):
    from snow_agent.core.agent_runtime import buddy_gate
    main, other = make_entries(tmp_path)
    decision = DecisionModel("opencode-go", "jev-1.16", DecisionKey("private-test-key"))
    save_decision_model(decision)
    calls, sessions = [], []
    release = asyncio.Event()

    async def ask(choice, entries, **kwargs):
        assert choice == decision and kwargs["question"] == "enter"
        calls.append(kwargs)
        if len(calls) == 2:
            await release.wait()
            return 0.7
        return 0.69

    monkeypatch.setattr(buddy_gate, "ask_probability", ask)

    def factory(entry, tools, **kwargs):
        replies = ["already clear", "second reply"] if not sessions else ["extra detail", "manual answer"]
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
            assert app._input.text == "keep typing"
            session, tools, kwargs = sessions[1]
            assert session.entry == main and kwargs["system_prompt"] == default_buddy().prompt
            assert tools.allows("Read") and not tools.allows("Write")
            assert "second reply" in session.turn_texts[0] and "already clear" not in session.turn_texts[0]
            assert "second reply" not in kwargs["primer"]
            app._input.set_draft("/ask tell me")
            await pilot.press("enter")
            await wait_until(lambda: "manual answer" in transcript(app), pilot)
            assert len(calls) == 2 and len(sessions) == 2
            assert session.turn_texts[-1].startswith("tell me")

    asyncio.run(scenario())


def test_buddy_explicit_model_and_cancel_pending_decision(tmp_path, snow_config, monkeypatch):
    from snow_agent.core.agent_runtime import (
        AgentRuntime, INTERACTIVE_CAPABILITIES, RuntimeSpec, TurnCommitted, buddy_gate,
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

    monkeypatch.setattr(buddy_gate, "_evaluate", delayed)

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


def test_decision_provider_is_private_and_unavailable_model_stays_silent(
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

        assert await admit() is None
        snow_config.mkdir(exist_ok=True)
        decision_path().write_text(f"model: {main.id}\n")
        assert await admit() is None
        decision_path().write_text("bad: [")
        assert await admit() is None
        assert not calls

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
        assert body["model"] == "jev-1.14" and body["state"] == evidence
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
            assert (snow_config / "buddy_state.yaml").stat().st_mode & 0o777 == 0o600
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
