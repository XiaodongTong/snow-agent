"""Read-only Buddy previews and confirmed forks in the in-terminal session picker."""

import asyncio
import json
import os
from dataclasses import replace

import pytest
from tests._agent_tui_harness import assert_inline_card, screen_query, transcript, wait_until
from textual.widgets import Static

from snow_agent.core import agent_loop
from snow_agent.core.agent_buddies import default_buddy
from snow_agent.core.agent_runtime import INTERACTIVE_CAPABILITIES, AgentRuntime, RuntimeSpec
from snow_agent.core.agent_session_store import SessionStore
from snow_agent.entrypoints.tui import AgentTuiApp
from test_agent_runtime import _reply, _ScriptedAdapter, _write_models_yaml


def test_buddy_preview_is_read_only_until_fork_and_independent_afterwards(
    tmp_path, monkeypatch, snow_config,
):
    config, _ = _write_models_yaml(tmp_path)
    fake = _ScriptedAdapter([
        _reply("main-before"),
        _reply("early-idea\n\n```mermaid\nflowchart LR\n A --> B\n```"),
        _reply("peer-only"),
        _reply("mentor-answer"),
        _reply("main-after"),
        _reply("independent-result"),
    ])
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: fake)
    spec = RuntimeSpec(capabilities=INTERACTIVE_CAPABILITIES, config_path=config, cwd=tmp_path)
    store = SessionStore()

    async def seed():
        rt = AgentRuntime.open(spec)
        buddy = replace(default_buddy(), model="m2")
        try:
            rt.submit("original task")
            assert (await rt.wait_for_completion()).ok
            assert (await rt.ask_buddy(buddy, "private-trace", lambda _: None, automatic=True)).ok
            assert (await rt.ask_buddy(replace(buddy, name="peer"), "other", lambda _: None)).ok
            assert (await rt.ask_buddy(buddy, "why this?", lambda _: None)).ok
            rt.submit("continue task")
            assert (await rt.wait_for_completion()).ok
            return rt.session_id
        finally:
            await rt.close()

    async def scenario():
        parent = await seed()
        rt = AgentRuntime.open(replace(spec, session_id=parent))
        app = AgentTuiApp(runtime=rt)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            rendered = transcript(app)
            assert "✦ mentor" in rendered and "✦ peer" in rendered
            ordered = ["main-before", "early-idea", "peer-only", "/ask mentor why this?",
                       "mentor-answer", "main-after"]
            assert sorted(ordered, key=rendered.index) == ordered
            assert "Mermaid ↗" in rendered and "private-trace" not in rendered
            await pilot.press("ctrl+o")
            assert "A --> B" in transcript(app) and transcript(app).count("early-idea") == 1

            app._input.set_draft("/resume")
            await pilot.press("enter")
            await wait_until(lambda: bool(screen_query(app, "#session-picker-options")), pilot)
            choices = str(app.screen.query_one("#session-picker-options", Static).content)
            assert choices.index("original task") < choices.index("✦ mentor")
            assert "✦ peer" in choices
            await pilot.press(*"mentor", "enter")
            await wait_until(lambda: bool(screen_query(app, "#buddy-fork")), pilot)
            assert_inline_card(app)
            preview = transcript(app).split("Buddy · mentor")[-1]
            assert "peer-only" not in preview and "private-trace" not in preview
            assert all(phrase in preview for phrase in ordered if phrase != "peer-only")
            notice = app.screen.query_one("#buddy-fork-notice", Static)
            assert notice.region.height >= 2 and notice.region.bottom < app.size.height
            assert app._input.disabled and not app._input.has_focus
            await pilot.press("x", "z", "ctrl+c")
            await wait_until(lambda: len(app.screen_stack) == 1, pilot)
            assert app._input.has_focus and app._input.text == "" and not app._exit_window_open
            assert rt.session_id == parent and len(store.list_sessions()["sessions"]) == 1
            thread_id = next(
                t["session_id"] for t in rt.list_buddy_sessions() if t["name"] == "mentor"
            )

            app.execute_command(f"/resume {thread_id}")
            await wait_until(lambda: bool(screen_query(app, "#buddy-fork")), pilot)
            before = transcript(app).count("early-idea")
            assert len(fake.requests) == 5 and len(store.list_sessions()["sessions"]) == 1
            await pilot.press("enter")
            await wait_until(lambda: rt.session_id != parent, pilot)
            fork = rt.session_id
            assert rt.entry.id == "m2" and app._input.has_focus
            assert transcript(app).count("early-idea") == before
            assert len(store.list_sessions()["sessions"]) == 2
            await pilot.press("ctrl+o")
            assert "A --> B" in transcript(app)
            assert transcript(app).count("early-idea") == 1
            assert "peer-only" not in transcript(app) and "private-trace" not in transcript(app)
            app._input.set_draft("explore the idea")
            await pilot.press("enter")
            await wait_until(lambda: "independent-result" in transcript(app), pilot)
            assert "Write" in fake.requests[-1]["tool_names"]
            assert "mentor-answer" in str(fake.requests[-1]["history"])
            assert "peer-only" not in str(fake.requests[-1]["history"])
            app.execute_command(f"/resume {parent}")
            await wait_until(lambda: rt.session_id == parent, pilot)
            await pilot.press("ctrl+o")
            restored = transcript(app)
            assert sorted(ordered, key=restored.index) == ordered
            assert "independent-result" not in restored
            assert len(store.load_session(fork).messages) > len(store.load_session(parent).messages)

    asyncio.run(scenario())


def test_resume_replays_buddy_replies_with_saved_main_transcripts(
    tmp_path, monkeypatch, snow_config,
):
    """Real chat turns save transcripts; resuming main still interleaves Buddy replies."""
    from snow_agent.core.agent_runtime import buddy_gate

    config, _ = _write_models_yaml(tmp_path)
    admission = _ScriptedAdapter([_reply("0.12345678"), _reply("0.23456789")])
    monkeypatch.setattr(buddy_gate, "build_adapter", lambda *_: admission)
    fake = _ScriptedAdapter([
        _reply("main-turn-1"),
        _reply("mentor-after-1"),
        _reply("main-turn-2"),
        _reply("mentor-after-2"),
    ])
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: fake)
    spec = RuntimeSpec(capabilities=INTERACTIVE_CAPABILITIES, config_path=config, cwd=tmp_path)

    async def scenario():
        rt = AgentRuntime.open(spec)
        app = AgentTuiApp(runtime=rt)
        async with app.run_test(size=(80, 24)) as pilot:
            app.execute_command("/buddy")
            app._input.set_draft("first main prompt")
            await pilot.press("enter")
            await wait_until(lambda: "main-turn-1" in transcript(app), pilot)
            await wait_until(lambda: len(admission.requests) == 1, pilot)
            assert not rt.list_buddy_sessions()
            app._input.set_draft("/ask explain first")
            await pilot.press("enter")
            await wait_until(lambda: "mentor-after-1" in transcript(app), pilot)
            app._input.set_draft("second main prompt")
            await pilot.press("enter")
            await wait_until(lambda: "main-turn-2" in transcript(app), pilot)
            await wait_until(lambda: len(admission.requests) == 2, pilot)
            system, user = admission.requests[1]["history"]
            assert system == admission.requests[0]["history"][0]
            assert system.role == "system"
            assert default_buddy().activation_prompt in system.display_text()
            assert user.role == "user" and json.loads(user.display_text()) == {
                "user": "second main prompt", "assistant": "main-turn-2",
            }
            app._input.set_draft("/ask explain second")
            await pilot.press("enter")
            await wait_until(lambda: "mentor-after-2" in transcript(app), pilot)
            parent = rt.session_id
            thread, = rt.list_buddy_sessions()
            assert thread["turn_count"] == 2

        store = SessionStore()
        assert len(store.list_sessions()["sessions"]) == 1
        assert store.get_session_meta(parent).turn_count == 2
        paths = list((snow_config / "sessions").glob("*.jsonl"))
        assert {path.stem for path in paths} == {parent, thread["session_id"]}
        history = str(fake.requests) + "".join(path.read_text() for path in paths)
        for text in ("0.12345678", "0.23456789", default_buddy().activation_prompt):
            assert text not in history

        # Reopen the saved main session: Buddy Q&A must replay in exact order.
        reopened = AgentRuntime.open(replace(spec, session_id=parent))
        app2 = AgentTuiApp(runtime=reopened)
        async with app2.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            rendered = transcript(app2)
            expected = [
                "first main prompt",
                "main-turn-1",
                "/ask mentor explain first",
                "mentor-after-1",
                "second main prompt",
                "main-turn-2",
                "/ask mentor explain second",
                "mentor-after-2",
            ]
            assert all(item in rendered for item in expected)
            assert sorted(expected, key=rendered.index) == expected
            await pilot.press("ctrl+o")
            expanded = transcript(app2)
            assert sorted(expected, key=expanded.index) == expected

    asyncio.run(scenario())


@pytest.mark.e2e
@pytest.mark.skipif(os.name != "posix", reason="The PTY harness requires POSIX.")
def test_buddy_preview_and_confirmation_on_an_80_column_terminal(tmp_path):
    from test_agent_chat_inline_e2e import (
        _ModeledInlineTerminal,
        _set_pty_winsz,
        _submit,
        _wait_vt,
    )
    from test_agent_first_run_e2e import LocalEndpoints, PtyCli, _chat_env

    endpoints = LocalEndpoints()
    config = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = SessionStore(config)
    cli = PtyCli(
        ["agent", "chat"], env=_chat_env(config, endpoints), cwd=workspace, foreground=True,
    )
    try:
        fd = cli._master
        assert fd is not None
        _set_pty_winsz(fd, 80, 24)
        vt = _ModeledInlineTerminal(80, 24, lambda payload: os.write(fd, payload))
        cursor = 0

        def expect(text):
            nonlocal cursor
            cursor = _wait_vt(cli, vt, cursor, lambda: any(
                text in line for line in vt.viewport_lines()
            ), timeout=8)

        expect("❯ Message Snow")
        _submit(cli, "main task")
        expect("echo: main task (done)")
        _submit(cli, "/buddy")
        expect("mentor enabled")
        _submit(cli, "/ask inspect")
        expect("echo: inspect (done)")
        assert "/ask mentor inspect" in vt.full_text()
        _submit(cli, "/resume")
        expect("Resume session")
        cli.send("\x1b[B")
        expect("2/2 · page")
        cli.send("\r")
        expect("enter fork chat")
        visible = "\n".join(vt.viewport_lines())
        assert "Read-only Buddy history" in visible
        assert "original chat or Buddy history" in visible
        assert "echo: main task (done)" in visible and "echo: inspect (done)" in visible
        assert "❯ Message Snow" not in visible
        assert len(store.list_sessions()["sessions"]) == 1
        before = vt.full_text().count("echo: inspect (done)")
        cli.send("\r")
        expect("Independent chat")
        expect("❯ Message Snow")
        assert vt.full_text().count("echo: inspect (done)") == before
        assert len(store.list_sessions()["sessions"]) == 2
        assert len(endpoints.chat_requests) == 2
        _submit(cli, "/exit")
        assert cli.wait_exit(timeout=10) == 0
    finally:
        cli.close()
        endpoints.stop()
