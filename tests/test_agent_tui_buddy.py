"""Chat companion Buddies: toggling through /buddy and draft handling."""

import asyncio
import json
from dataclasses import replace

from tests._agent_tui_harness import (
    FakeTuiSession,
    make_entries,
    transcript,
    wait_until,
)

from snow_agent.core.agent_events import TurnFinished
from snow_agent.core.agent_buddies import (
    DEFAULT_ACTIVATION_PROMPT,
    default_buddy,
    load_buddies,
    load_decision_model,
    manage_buddies,
    save_decision_model,
)
from snow_agent.core.agent_runtime.buddy_gate import _enter_decision
from snow_agent.core.agent_tools import WorkspaceTools
from snow_agent.entrypoints.tui import AgentTuiApp


def _app(tmp_path):
    entry, _ = make_entries(tmp_path)
    sessions = []

    def factory(entry, tools, **kwargs):
        session = FakeTuiSession(entry, [[TurnFinished("reply", ())]])
        sessions.append(session)
        return session

    app = AgentTuiApp(
        entries=(entry,),
        entry=entry,
        tools=WorkspaceTools(tmp_path),
        session_factory=factory,
    )
    return app, sessions


def test_buddy_commands_clear_the_draft(tmp_path, snow_config):
    app, sessions = _app(tmp_path)

    async def scenario():
        async with app.run_test(size=(96, 30)) as pilot:
            app._input.set_draft("/ask anything")
            await pilot.press("enter")
            await wait_until(lambda: "尚未开启 Buddy" in transcript(app), pilot)
            assert app._input.text == ""
            app._input.set_draft("/buddy")
            await pilot.press("enter")
            await wait_until(lambda: "已开启" in transcript(app), pilot)
            assert app._input.text == ""
            assert "mentor" in app._active_buddies
            app._input.set_draft("/buddy mentor")
            await pilot.press("enter")
            await wait_until(lambda: "已关闭" in transcript(app), pilot)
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

    save_decision_model("opencode-go/decision-model")
    assert load_decision_model() == "opencode-go/decision-model"


def test_buddy_admission_decision_fails_closed():
    assert _enter_decision('{"enter": true}')
    assert not _enter_decision('{"enter": false}')
    assert not _enter_decision("yes")
    assert not _enter_decision('{"enter": "true"}')

    assert not _enter_decision('{"enter": 1}')
    assert not _enter_decision('{"enter": false, "enter": true}')
    assert not _enter_decision('{"enter": true, "other": 1}')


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
    from snow_agent.core.model_messages import AssistantDone, StreamDone

    main, decision = make_entries(tmp_path)
    save_decision_model(decision.id)
    calls, sessions = [], []
    release = asyncio.Event()

    class Adapter:
        async def stream(self, messages, tools, key, *, thinking):
            assert not tools
            calls.append(messages)
            if len(calls) == 2:
                await release.wait()
            yield AssistantDone({"role": "assistant", "content": json.dumps({"enter": len(calls) == 2})})
            yield StreamDone()

    def adapter(entry, session_id):
        assert entry == decision and session_id
        return Adapter()

    monkeypatch.setattr(buddy_gate, "build_adapter", adapter)

    def factory(entry, tools, **kwargs):
        replies = ["already clear", "second reply"] if not sessions else ["extra detail", "manual answer"]
        session = FakeTuiSession(entry, [[TurnFinished(text, ())] for text in replies])
        sessions.append((session, tools, kwargs))
        return session

    from snow_agent.core.agent_models import ModelsConfig
    from snow_agent.core.agent_sessions import open_or_resume_session

    config = ModelsConfig((main, decision), main.id, tmp_path / "models.yaml")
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
            assert DEFAULT_ACTIVATION_PROMPT in calls[-1][0]["content"]
            assert json.loads(calls[-1][1]["content"]) == {"user": "two", "assistant": "second reply"}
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
    from snow_agent.core.agent_buddies import decision_path
    from snow_agent.core.agent_runtime import TurnCommitted, buddy_gate
    from snow_agent.core.model_messages import AssistantDone, StreamDone

    main, _ = make_entries(tmp_path)
    turn = TurnCommitted(None, 1, 1, "question", "reply fake-tui-key", (), False, "user")
    calls = []

    class Adapter:
        async def stream(self, messages, tools, key, *, thinking):
            calls.append((messages, key))
            yield AssistantDone({"role": "assistant", "content": '{"enter":true}'})
            yield StreamDone()

    def build(entry, session_id):
        assert entry.id == "separate/decision"
        return Adapter()

    monkeypatch.setattr(buddy_gate, "build_adapter", build)

    async def scenario():
        buddy = default_buddy()
        save_decision_model("separate/decision", provider={
            "id": "separate", "protocol": "openai", "base_url": "https://example.com/v1",
            "api_key": "private-test-key", "models": [{"id": "decision"}],
        })
        assert decision_path().stat().st_mode & 0o777 == 0o600
        evidence = await buddy_gate.admitted_exchange(buddy, main, (main,), turn)
        assert evidence and "[redacted]" in evidence and "fake-tui-key" not in evidence
        messages, key = calls[0]
        assert key == "private-test-key" and len(messages) == 2
        assert messages[-1]["content"] == evidence and buddy.prompt not in messages[0]["content"]
        save_decision_model("unavailable")
        assert await buddy_gate.admitted_exchange(buddy, main, (main,), turn) is None
        decision_path().write_text("bad: [")
        assert await buddy_gate.admitted_exchange(buddy, main, (main,), turn) is None
        assert len(calls) == 1

    asyncio.run(scenario())
