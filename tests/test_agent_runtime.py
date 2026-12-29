"""Headless and cross-entrypoint acceptance tests for :mod:`snow_agent.core.agent_runtime`.

Exercises the shared ``AgentRuntime`` directly without Textual or CLI parsing,
and verifies parity across headless Runtime, CLI (positional prompt / stdin)
and TUI (``AgentTuiApp``) for every acceptance scenario.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import sys
import threading
import time
from collections.abc import AsyncIterator
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest
import yaml
from tests._agent_tui_harness import transcript, wait_until

from _platform_checks import probe_pid, shell_command
from snow_agent.cli.app import run_cli
from snow_agent.core import agent_loop
from snow_agent.core.agent_background import BackgroundNotification
from snow_agent.core.agent_events import (
    ModelRecoveryWait,
    SteerInjected,
    TurnCancelled,
    TurnFailed,
    TurnFinished,
)
from snow_agent.core.agent_goal import (
    STOP_STEERING_AT_BUDGET,
    GoalBudget,
    GoalCheckStarted,
    GoalCriteria,
)
from snow_agent.core.agent_models import ModelEntry, ModelsConfig
from snow_agent.core.agent_plan import AUTO, PLAN, PLAN_TOOL, QUESTION_TOOL
from snow_agent.core.agent_runtime import (
    INTERACTIVE_CAPABILITIES,
    ONESHOT_CAPABILITIES,
    AgentRuntime,
    GoalEventObserved,
    InteractionRequested,
    RuntimeEvent,
    RuntimeSpec,
    TurnCommitted,
    TurnEnded,
    TurnEventObserved,
    TurnPersistenceFailed,
)
from snow_agent.core.agent_runtime.session.assembly import (
    build_reviewer_session,
    build_root_tools,
)
from snow_agent.core.agent_session_store import SessionLock, SessionStore
from snow_agent.core.agent_sessions import open_or_resume_session
from snow_agent.core.errors import SnowError
from snow_agent.core.model_adapter import (
    AssistantDone,
    NeutralMessage,
    StreamDone,
    ThinkingEnded,
)
from snow_agent.core.model_adapter import (
    TextDelta as AdapterTextDelta,
)
from snow_agent.core.model_adapter import (
    ThinkingDelta as AdapterThinkingDelta,
)
from snow_agent.core.model_adapter import (
    ToolCall as AdapterToolCall,
)
from snow_agent.core.model_anthropic import AnthropicModelAdapter, _anthropic_tools
from snow_agent.core.model_limits import LimitSignal
from snow_agent.core.model_messages import TextPart, ToolCallPart
from snow_agent.core.model_transport import ModelLimitError
from snow_agent.entrypoints import tui

# ---- shared test helpers ---------------------------------------------------------


def _write_models_yaml(
    tmp_path: Path,
    *,
    models: tuple[tuple[str, str, str], ...] = (
        ("m1", "openai", "gpt-test-1"),
        ("m2", "openai", "gpt-test-2"),
    ),
) -> tuple[Path, Path]:
    key = tmp_path / "k.env"
    key.write_text("fake-runtime-key\n", encoding="utf-8")
    doc = {
        "default_model": models[0][0],
        "models": [
            {
                "id": mid,
                "provider": provider,
                "protocol": "openai",
                "base_url": "https://api.example.com/v1",
                "model": model,
                "api_key_file": key.name,
            }
            for mid, provider, model in models
        ],
    }
    cfg = tmp_path / "models.yaml"
    cfg.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return cfg, key


def _make_entry(tmp_path: Path, model_id: str = "m1") -> ModelEntry:
    key = tmp_path / "k.env"
    if not key.exists():
        key.write_text("fake-runtime-key\n", encoding="utf-8")
    return ModelEntry(
        id=model_id,
        provider="openai",
        protocol="openai",
        base_url="https://api.example.com/v1",
        model=model_id,
        api_key_path=key,
    )


class _ScriptedAdapter:
    """Deterministic model adapter recording normalized request histories."""

    def __init__(self, steps: list[Any]) -> None:
        self._steps = list(steps)
        self.requests: list[dict[str, Any]] = []

    async def stream(
        self,
        history: list[NeutralMessage],
        tools: list[dict[str, Any]],
        api_key: str,
        *,
        thinking: Any = None,
    ) -> AsyncIterator[Any]:
        del api_key, thinking
        self.requests.append(
            {
                "history": list(history),
                "tool_names": [t["name"] for t in tools],
            }
        )
        step = self._steps.pop(0)
        if callable(step):
            step = step(history, tools)
            if inspect.isawaitable(step):
                step = await step
        if isinstance(step, BaseException):
            raise step
        for ev in step:
            yield ev


def _reply(text: str) -> list[Any]:
    return [
        AdapterTextDelta(text),
        AssistantDone(NeutralMessage("assistant", (TextPart(text),))),
        StreamDone(),
    ]


def _tool_call(call_id: str, name: str, arguments: dict[str, Any]) -> list[Any]:
    part = ToolCallPart(call_id, name, arguments, json.dumps(arguments))
    return [
        AdapterToolCall(call_id=call_id, name=name, arguments=arguments),
        AssistantDone(NeutralMessage("assistant", (part,))),
        StreamDone(),
    ]


def _user_texts(history: list[NeutralMessage]) -> list[str]:
    texts = []
    for msg in history:
        if msg.role == "user":
            joined = "".join(getattr(p, "text", "") for p in msg.parts)
            if not joined.startswith("Workspace:"):
                texts.append(joined)
    return texts


def _tool_pairs(history: list[NeutralMessage]) -> list[tuple[str, str, bool]]:
    pairs: list[tuple[str, str, bool]] = []
    for msg in history:
        for part in msg.parts:
            if getattr(part, "call_id", None) and hasattr(part, "content"):
                data = json.loads(part.content)
                pairs.append((part.name, part.call_id, bool(data.get("ok"))))
    return pairs


async def _wait_idle(rt: AgentRuntime, predicate: Any, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("runtime condition not met before timeout")


def test_runtime_thinking_only_during_visible_reasoning(tmp_path, monkeypatch):
    cfg, _ = _write_models_yaml(tmp_path)
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(tmp_path / "config"))
    adapter = _ScriptedAdapter([
        [AdapterThinkingDelta(" "), AdapterThinkingDelta("plan"), ThinkingEnded(),
         *_tool_call("c1", "Glob", {"pattern": "*.md"})],
        [AdapterThinkingDelta("again"), *_reply("done")],
    ])
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: adapter)
    phases = []

    async def run():
        rt = AgentRuntime.open(RuntimeSpec(
            capabilities=ONESHOT_CAPABILITIES, config_path=cfg, cwd=tmp_path,
        ))

        def observe(event):
            if isinstance(event, TurnEventObserved):
                snapshot = rt.snapshot()
                phases.append((type(event.event).__name__, snapshot.streaming_thinking))

        rt.subscribe(observe)
        try:
            rt.submit("start")
            assert not rt.snapshot().streaming_thinking
            assert (await rt.wait_for_completion()).ok
            assert not rt.snapshot().streaming_thinking
        finally:
            await rt.close()

    asyncio.run(run())
    assert [kind for kind, thinking in phases if thinking] == ["ThinkingDelta", "ThinkingDelta"]
    assert phases[:3] == [
        ("ThinkingDelta", False), ("ThinkingDelta", True), ("ThinkingEnded", False)
    ]
    assert ("ToolCallStarted", False) in phases
    assert ("ToolCallFinished", False) in phases
    assert ("TextDelta", False) in phases


# ---- Scenario 1: Parity across headless Runtime, CLI (positional prompt / stdin), TUI ----


def test_same_task_and_skill_parity_across_runtime_cli_and_tui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Same skill command + tool call produces identical requests, pairing, and DB commits."""
    cfg_path, _ = _write_models_yaml(tmp_path)
    recorded: dict[str, dict[str, Any]] = {}

    def _make_workspace(name: str) -> tuple[Path, Path]:
        ws = tmp_path / f"ws_{name}"
        ws.mkdir()
        skill_dir = ws / ".agents" / "skills" / "greet"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: greet\ndescription: Greet a target\n---\nAlways write hello.txt.\n",
            encoding="utf-8",
        )
        cfg_dir = tmp_path / f"cfg_{name}"
        cfg_dir.mkdir()
        return ws, cfg_dir

    def _steps() -> list[Any]:
        return [
            _tool_call("c1", "Write", {"file_path": "hello.txt", "content": "hi world\n"}),
            _reply("greeted world"),
        ]

    # 1. Headless AgentRuntime (no Textual, no CLI)
    ws_rt, cfg_rt = _make_workspace("runtime")
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(cfg_rt))
    rt_adapter = _ScriptedAdapter(_steps())
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: rt_adapter)

    async def _run_headless() -> tuple[Any, list[RuntimeEvent]]:
        events: list[RuntimeEvent] = []
        rt = AgentRuntime.open(
            RuntimeSpec(
                capabilities=ONESHOT_CAPABILITIES,
                config_path=cfg_path,
                cwd=ws_rt,
            )
        )
        rt.subscribe(events.append)
        try:
            rt.submit("/greet world")
            outcome = await rt.wait_for_completion()
            return outcome, events
        finally:
            await rt.close()

    rt_outcome, rt_events = asyncio.run(_run_headless())
    assert rt_outcome.ok and rt_outcome.reply == "greeted world"
    assert sum(isinstance(e, TurnCommitted) for e in rt_events) == 1
    # The end event carries the final reply so hosts can announce it without the stream.
    assert [(e.outcome, e.reply) for e in rt_events if isinstance(e, TurnEnded)] == [
        ("finished", "greeted world")
    ]
    rt_store = SessionStore(cfg_rt)
    rt_loaded = rt_store.load_session(rt_outcome.session_id, include_turns=True)
    recorded["runtime"] = {
        "user_texts": _user_texts(rt_adapter.requests[-1]["history"]),
        "tool_pairs": _tool_pairs(rt_adapter.requests[-1]["history"]),
        "turn_count": rt_loaded.turn_count,
        "user_preview": rt_store.show_session(rt_outcome.session_id)["turns"][0].user_preview,
        "file_content": (ws_rt / "hello.txt").read_text(encoding="utf-8"),
    }

    # 2. CLI positional prompt with --json
    ws_cli, cfg_cli = _make_workspace("cli_task")
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(cfg_cli))
    cli_adapter = _ScriptedAdapter(_steps())
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: cli_adapter)
    rc = run_cli(
        [
            "agent", "run", "--config", str(cfg_path), "--cwd", str(ws_cli),
            "/greet world", "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True and payload["reply"] == "greeted world"
    assert payload["files"] == [{"path": "hello.txt", "change": "created"}]
    cli_store = SessionStore(cfg_cli)
    cli_loaded = cli_store.load_session(payload["session_id"], include_turns=True)
    recorded["cli_task"] = {
        "user_texts": _user_texts(cli_adapter.requests[-1]["history"]),
        "tool_pairs": _tool_pairs(cli_adapter.requests[-1]["history"]),
        "turn_count": cli_loaded.turn_count,
        "user_preview": cli_store.show_session(payload["session_id"])["turns"][0].user_preview,
        "file_content": (ws_cli / "hello.txt").read_text(encoding="utf-8"),
    }

    # 3. CLI stdin (text output)
    ws_stdin, cfg_stdin = _make_workspace("cli_stdin")
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(cfg_stdin))
    stdin_adapter = _ScriptedAdapter(_steps())
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: stdin_adapter)
    import io
    monkeypatch.setattr(sys, "stdin", io.StringIO("/greet world"))
    rc_stdin = run_cli(
        ["agent", "run", "--config", str(cfg_path), "--cwd", str(ws_stdin)]
    )
    assert rc_stdin == 0
    out_text = capsys.readouterr().out
    assert "greeted world" in out_text and "hello.txt (created)" in out_text
    stdin_store = SessionStore(cfg_stdin)
    stdin_sid = stdin_store.list_sessions(cwd=str(ws_stdin))["sessions"][0].session_id
    stdin_loaded = stdin_store.load_session(stdin_sid, include_turns=True)
    recorded["cli_stdin"] = {
        "user_texts": _user_texts(stdin_adapter.requests[-1]["history"]),
        "tool_pairs": _tool_pairs(stdin_adapter.requests[-1]["history"]),
        "turn_count": stdin_loaded.turn_count,
        "user_preview": stdin_store.show_session(stdin_sid)["turns"][0].user_preview,
        "file_content": (ws_stdin / "hello.txt").read_text(encoding="utf-8"),
    }

    # 4. TUI AgentTuiApp
    ws_tui, cfg_tui = _make_workspace("tui")
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(cfg_tui))
    tui_adapter = _ScriptedAdapter(_steps())
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: tui_adapter)

    async def _run_tui() -> str:
        rt = AgentRuntime.open(
            RuntimeSpec(
                capabilities=INTERACTIVE_CAPABILITIES,
                config_path=cfg_path,
                cwd=ws_tui,
            )
        )
        app = tui.AgentTuiApp(runtime=rt)
        async with app.run_test(size=(90, 24)) as pilot:
            await pilot.pause()
            app._input.text = "/greet world"
            await pilot.press("enter")
            await wait_until(
                lambda: not app.turn_running and "greeted world" in transcript(app),
                pilot,
                timeout=5.0,
            )
            return app._chat.session_id or ""

    tui_sid = asyncio.run(_run_tui())
    tui_store = SessionStore(cfg_tui)
    tui_loaded = tui_store.load_session(tui_sid, include_turns=True)
    recorded["tui"] = {
        "user_texts": _user_texts(tui_adapter.requests[-1]["history"]),
        "tool_pairs": _tool_pairs(tui_adapter.requests[-1]["history"]),
        "turn_count": tui_loaded.turn_count,
        "user_preview": tui_store.show_session(tui_sid)["turns"][0].user_preview,
        "file_content": (ws_tui / "hello.txt").read_text(encoding="utf-8"),
    }

    # Normalize workspace-specific path inside skill expansion before comparing all 4.
    def _norm(item: dict[str, Any], ws: Path) -> dict[str, Any]:
        return {
            **item,
            "user_texts": [t.replace(str(ws), "<WS>") for t in item["user_texts"]],
        }

    baseline = _norm(recorded["runtime"], ws_rt)
    assert baseline["turn_count"] == 1
    assert baseline["user_preview"] == "/greet world"
    assert any("Always write hello.txt." in t for t in baseline["user_texts"])
    assert _norm(recorded["cli_task"], ws_cli) == baseline
    assert _norm(recorded["cli_stdin"], ws_stdin) == baseline
    assert _norm(recorded["tui"], ws_tui) == baseline


# ---- Scenario 2: Shared tool assembly across Auto, Plan, Subagent, Reviewer ----


def test_shared_tool_assembly_and_permissions_without_tui(tmp_path: Path) -> None:
    """Auto, Plan, Subagent and Reviewer enforce consistent schemas and refusals."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text("hello\n", encoding="utf-8")

    # Non-interactive vs interactive Auto tool definitions match (excluding interactive host tools).
    tools_oneshot = build_root_tools(ws, interactive=False)
    tools_interactive = build_root_tools(ws, interactive=True)
    try:
        assert [s["name"] for s in tools_oneshot.schemas(history=True)] == [
            s["name"] for s in tools_interactive.schemas(history=True)
        ]
        assert not tools_interactive.allows("TaskStop")
        assert tools_oneshot.execute("Read", {"file_path": "a.txt"}) == (
            tools_interactive.execute("Read", {"file_path": "a.txt"})
        )

        # Plan mode: hides Write/Edit/Bash and refuses direct calls with zero side effects.
        tools_oneshot.set_mode(PLAN)
        plan_names = {s["name"] for s in tools_oneshot.schemas(history=True)}
        assert not (plan_names & {"Write", "Edit", "Bash", QUESTION_TOOL, PLAN_TOOL})
        res_write = tools_oneshot.execute("Write", {"file_path": "nope.txt", "content": "x"})
        assert res_write["ok"] is False and res_write["error"]["code"] == "tool_not_allowed"
        res_bash = tools_oneshot.execute("Bash", {"command": "echo hi > nope.txt"})
        assert res_bash["ok"] is False and res_bash["error"]["code"] == "tool_not_allowed"
        assert not (ws / "nope.txt").exists()

        # Subagent spawned from Plan mode: strictly read-only, no history/interactive/subagent.
        sub_tools = tools_oneshot.for_subagent(None)
        try:
            sub_names = {s["name"] for s in sub_tools.schemas(history=True)}
            assert sub_names <= {"Glob", "Grep", "Read", "WebFetch", "WebSearch"}
            res_sub = sub_tools.execute("Write", {"file_path": "sub.txt", "content": "x"})
            assert res_sub["ok"] is False and not (ws / "sub.txt").exists()
        finally:
            sub_tools.close()

        # Reviewer: strictly Glob / Grep / Read, direct Write/Bash refused without side effects.
        entry = _make_entry(tmp_path)
        rev_session, _ = build_reviewer_session(entry, ws)
        rev_names = {s["name"] for s in rev_session._tools.schemas()}
        assert rev_names == {"Glob", "Grep", "Read"}
        rev_write = rev_session._tools.execute("Write", {"file_path": "rev.txt", "content": "x"})
        assert rev_write["ok"] is False and rev_write["error"]["code"] == "tool_not_allowed"
        assert not (ws / "rev.txt").exists()
    finally:
        tools_oneshot.close()
        tools_interactive.close()


# ---- Scenario 3: Mid-turn two queues + promote latest, oldest, recall, stop, rollback ----


def test_mid_turn_two_queues_promote_latest_and_remaining_next_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Promote latest mid-batch injects once at safe boundary; rest runs next."""
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg_path, _ = _write_models_yaml(tmp_path)
    store = SessionStore(tmp_path / "store")

    entered = threading.Event()
    release = threading.Event()
    tools = build_root_tools(ws, model_config_path=cfg_path, interactive=True)
    orig_execute = tools.execute

    def _gated_execute(name: str, params: dict[str, Any]) -> dict[str, Any]:
        if name == "Read":
            entered.set()
            release.wait(timeout=5.0)
        return orig_execute(name, params)

    tools.execute = _gated_execute  # type: ignore[method-assign]
    (ws / "note.txt").write_text("data\n", encoding="utf-8")

    adapter = _ScriptedAdapter(
        [
            _tool_call("t1", "Read", {"file_path": "note.txt"}),
            _reply("turn-1 with steer"),
            _reply("turn-2 for remaining queue"),
        ]
    )
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: adapter)

    async def _run() -> None:
        events: list[RuntimeEvent] = []
        rt = AgentRuntime.open(
            RuntimeSpec(
                capabilities=INTERACTIVE_CAPABILITIES,
                config_path=cfg_path,
                cwd=ws,
                store=store,
                tools=tools,
            )
        )
        rt.subscribe(events.append)
        try:
            rt.submit("start")
            await _wait_idle(rt, entered.is_set)
            rt.submit("queued-first", delivery="queue")
            rt.submit("queued-latest", delivery="queue")
            promoted = rt.promote(latest=True)
            assert promoted is not None and promoted.text == "queued-latest"
            assert [i.text for i in rt.snapshot().pending_steers] == ["queued-latest"]
            assert [i.text for i in rt.snapshot().pending_queues] == ["queued-first"]
            release.set()

            await _wait_idle(
                rt,
                lambda: not rt.turn_running
                and not rt.snapshot().pending_items
                and len(adapter.requests) == 3,
            )
            steers = [
                e.event
                for e in events
                if isinstance(e, TurnEventObserved) and isinstance(e.event, SteerInjected)
            ]
            assert len(steers) == 1
            assert steers[0].texts == ("queued-latest",)
            # Turn 1's second request got the steer after the tool paired; turn 2 got queued-first.
            assert "queued-latest" in _user_texts(adapter.requests[1]["history"])
            assert _user_texts(adapter.requests[2]["history"])[-1] == "queued-first"
            assert sum(isinstance(e, TurnCommitted) for e in events) == 2
        finally:
            await rt.close()
            tools.close()

    asyncio.run(_run())


def test_inbox_promote_oldest_recall_stop_pause_resume_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers promote(oldest), recall, stop/pause/resume, key failure pause and steer rollback."""
    ws = tmp_path / "ws"
    ws.mkdir()
    entry = _make_entry(tmp_path)

    gate = asyncio.Event()
    in_turn = asyncio.Event()

    async def _blocking_fail(history: Any, tools: Any) -> list[Any]:
        del history, tools
        in_turn.set()
        await gate.wait()
        raise SnowError("model_request_failed", "boom")

    adapter = _ScriptedAdapter(
        [
            _tool_call("c1", "Glob", {"pattern": "*"}),
            _blocking_fail,
            _reply("recovered-1"),
            _reply("recovered-2"),
        ]
    )
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: adapter)

    async def _run() -> None:
        events: list[RuntimeEvent] = []
        rt = AgentRuntime.open(
            RuntimeSpec(
                capabilities=INTERACTIVE_CAPABILITIES,
                entry=entry,
                cwd=ws,
                use_persistence=False,
            )
        )
        rt.subscribe(events.append)
        try:
            # 1. Stop before turn finishes -> inbox pauses, queued stays intact.
            rt.submit("first")
            await in_turn.wait()
            rt.submit("q1", delivery="queue")
            rt.submit("q2", delivery="queue")
            rt.submit("q3-recall", delivery="queue")
            recalled = rt.recall()
            assert recalled is not None and recalled.text == "q3-recall"
            promoted = rt.promote(latest=False)  # promote oldest (q1)
            assert promoted is not None and promoted.text == "q1"
            assert [i.text for i in rt.snapshot().pending_steers] == ["q1"]
            assert [i.text for i in rt.snapshot().pending_queues] == ["q2"]

            # Trigger failure after steer was pending; turn fails and pauses inbox.
            gate.set()
            await _wait_idle(rt, lambda: not rt.turn_running)
            assert rt.snapshot().inbox_paused is True
            failed_events = [
                e.event
                for e in events
                if isinstance(e, TurnEventObserved) and isinstance(e.event, TurnFailed)
            ]
            assert failed_events
            # Resume delivers steer (q1) first, then queue (q2).
            rt.resume_inbox()
            await _wait_idle(
                rt, lambda: not rt.turn_running and not rt.snapshot().pending_items
            )
            assert _user_texts(adapter.requests[-2]["history"])[-1] == "q1"
            assert _user_texts(adapter.requests[-1]["history"])[-1] == "q2"

            # 2. Inject steer at safe boundary then fail -> rolled_back_steers reports it!
            #    Also verify stop() during an active turn produces TurnCancelled and pauses inbox.
            cancel_entered = asyncio.Event()
            cancel_gate = asyncio.Event()

            async def _wait_cancel(history: Any, tools: Any) -> list[Any]:
                del history, tools
                cancel_entered.set()
                await cancel_gate.wait()
                return _reply("never")

            rb_entered = asyncio.Event()
            rb_gate = asyncio.Event()

            async def _wait_for_steer_redirect(history: Any, tools: Any) -> list[Any]:
                del history, tools
                rb_entered.set()
                await rb_gate.wait()
                return _reply("redirected")

            adapter._steps.extend(
                [
                    _wait_for_steer_redirect,
                    SnowError("model_request_failed", "boom after injected steer"),
                    _wait_cancel,
                    _reply("after-cancel"),
                ]
            )
            rt.submit("turn-with-steer-rb")
            await rb_entered.wait()
            rt.submit("steer-injected-rb", delivery="steer")
            await _wait_idle(rt, lambda: not rt.turn_running)
            rb_failed = [
                e.event
                for e in events
                if isinstance(e, TurnEventObserved)
                and isinstance(e.event, TurnFailed)
                and "boom after injected steer" in e.event.message
            ]
            assert len(rb_failed) == 1
            assert any(item.text == "steer-injected-rb" for item in rb_failed[0].rolled_back_steers)
            assert rt.snapshot().inbox_paused is True
            while rt.recall() is not None:
                pass
            rb_gate.set()
            rt.submit("will-cancel")
            await cancel_entered.wait()
            rt.submit("held-after-stop", delivery="queue")
            rt.stop()
            await _wait_idle(rt, lambda: not rt.turn_running)
            assert any(
                isinstance(e, TurnEventObserved) and isinstance(e.event, TurnCancelled)
                for e in events
            )
            assert rt.snapshot().inbox_paused is True
            rt.resume_inbox()
            await _wait_idle(
                rt, lambda: not rt.turn_running and not rt.snapshot().pending_items
            )
            assert _user_texts(adapter.requests[-1]["history"])[-1] == "held-after-stop"

            # 3. Key failure pauses only when pending items exist.
            entry.api_key_path.unlink()
            rt.submit("fail-key")
            rt.submit("after-key", delivery="queue")
            await _wait_idle(rt, lambda: not rt.turn_running)
            assert rt.snapshot().inbox_paused is True
            assert [i.text for i in rt.snapshot().pending_queues] == ["after-key"]
            assert any(
                isinstance(e, TurnEventObserved)
                and isinstance(e.event, TurnFailed)
                and e.event.code == "model_api_key_invalid"
                for e in events
            )
        finally:
            await rt.close()

    asyncio.run(_run())


# ---- Scenario 4: Teardown arrival order Queue A, Bg B, Queue C + barrier ----


def test_teardown_arrival_order_queue_a_bg_b_queue_c_with_barrier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Queue A, Bg B, Queue C arriving during teardown deliver strictly in order A, B, C."""
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg_path, _ = _write_models_yaml(tmp_path)
    store = SessionStore(tmp_path / "store")
    adapter = _ScriptedAdapter(
        [_reply("r0"), _reply("rA"), _reply("rB"), _reply("rC")]
    )
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: adapter)

    async def _run() -> None:
        injected = False
        concurrent_active = 0
        max_concurrent = 0
        commits: list[TurnCommitted] = []

        rt = AgentRuntime.open(
            RuntimeSpec(
                capabilities=INTERACTIVE_CAPABILITIES,
                config_path=cfg_path,
                cwd=ws,
                store=store,
            )
        )

        def _observer(ev: RuntimeEvent) -> None:
            nonlocal injected, concurrent_active, max_concurrent
            if isinstance(ev, TurnCommitted):
                commits.append(ev)
                if not injected:
                    # Right at commit/teardown boundary: enqueue A, Bg B, C in order.
                    injected = True
                    rt.submit("Queue A", delivery="queue")
                    mgr = rt._state.binding.background_manager()
                    assert mgr is not None
                    notif = BackgroundNotification(
                        command_id="bg-sync",
                        command="echo B",
                        pid=999,
                        exit_code=0,
                        stdout="done-B\n",
                        stderr="",
                        timed_out=False,
                        truncated=False,
                        note=None,
                        duration_ms=10,
                        seq=rt._state.inputs.inbox.allocate_seq(),
                    )
                    with mgr._lock:
                        mgr._pending_deliveries.append(notif)
                    mgr._notify_subscribers("completed", notif)
                    rt.submit("Queue C", delivery="queue")
            elif isinstance(ev, TurnEventObserved) and isinstance(ev.event, TurnFinished):
                pass
            if rt.turn_running:
                concurrent_active = 1
                max_concurrent = max(max_concurrent, concurrent_active)

        rt.subscribe(_observer)
        try:
            rt.submit("initial")
            await _wait_idle(
                rt,
                lambda: not rt.turn_running
                and not rt.snapshot().pending_items
                and len(adapter.requests) == 4,
            )
            assert max_concurrent == 1
            # Turn 1 = initial; Turn 2 = Queue A + Bg B at safe boundary; Turn 3 = Queue C.
            assert len(commits) == 3
            delivered = [_user_texts(req["history"])[-1] for req in adapter.requests]
            assert delivered[0] == "initial"
            assert delivered[1] == "Queue A"
            assert "[Background Bash Completed: bg-sync]" in delivered[2]
            assert delivered[3] == "Queue C"
            assert store.get_session_meta(rt.session_id).turn_count == 3

            # Part 2: Bg X (earlier seq) followed by Queue Y (later seq) -> Bg X starts first!
            adapter._steps.extend([_reply("rX"), _reply("rY")])
            mgr = rt._state.binding.background_manager()
            assert mgr is not None
            notif_x = BackgroundNotification(
                command_id="bg-first",
                command="echo X",
                pid=998,
                exit_code=0,
                stdout="done-X\n",
                stderr="",
                timed_out=False,
                truncated=False,
                note=None,
                duration_ms=5,
                seq=rt._state.inputs.inbox.allocate_seq(),
            )
            # Enqueue Bg X before Queue Y while temporarily paused, then resume at idle boundary.
            rt._state.inputs.notifications_paused = True
            rt._state.inputs.inbox_paused = True
            with mgr._lock:
                mgr._pending_deliveries.append(notif_x)
            rt.submit("Queue Y", delivery="queue", resume_if_paused=False)
            rt.resume_inbox()
            await _wait_idle(
                rt,
                lambda: not rt.turn_running
                and not rt.snapshot().pending_items
                and len(adapter.requests) == 6,
            )
            assert max_concurrent == 1
            assert len(commits) == 5
            assert "[Background Bash Completed: bg-first]" in _user_texts(
                adapter.requests[4]["history"]
            )[-1]
            assert _user_texts(adapter.requests[5]["history"])[-1] == "Queue Y"
        finally:
            await rt.close()

    asyncio.run(_run())


# ---- Scenario 5: Background Bash & Subagent delivery + pre/post-claim rollback ----


def test_oneshot_background_commands_preserve_request_prefix(tmp_path, monkeypatch):
    cfg, _ = _write_models_yaml(tmp_path)
    encoder = AnthropicModelAdapter(_make_entry(tmp_path))
    prefixes = []
    start = {"command": "sleep 3600", "background": True}

    def step(*calls):
        def respond(history, tools):
            # A tools-first prefix cache can reuse every prior serialized block.
            system = [p.text for m in history if m.role == "system" for p in m.parts]
            blocks = [_anthropic_tools(tools), system, *encoder.encode_history(history)]
            prefixes.append([json.dumps(block) for block in blocks])
            if not calls:
                return _reply("done")
            parts = tuple(ToolCallPart(*c, json.dumps(c[2])) for c in calls)
            return [
                *(AdapterToolCall(*c) for c in calls),
                AssistantDone(NeutralMessage("assistant", parts)),
                StreamDone(),
            ]
        return respond

    # Running at each request: none, bg-1, bg-2, none.
    adapter = _ScriptedAdapter([
        step(("first", "Bash", start)),
        step(
            ("stop-first", "TaskStop", {"task_id": "bg-1"}),
            ("repeat", "TaskStop", {"task_id": "bg-1"}),
            ("second", "Bash", start),
            ("guess", "TaskStop", {"task_id": "bg-2"}),
        ),
        step(("stop-second", "TaskStop", {"task_id": "bg-2"})),
        step(),
    ])
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: adapter)

    async def run():
        rt = AgentRuntime.open(RuntimeSpec(config_path=cfg, cwd=tmp_path))
        try:
            rt.submit("replace the background service")
            assert (await rt.wait_for_completion()).ok
            assert not rt.has_background_work
        finally:
            await rt.close()

    asyncio.run(asyncio.wait_for(run(), timeout=15))
    assert len(prefixes) == 4
    for previous, current in pairwise(prefixes):
        assert len(current) > len(previous) and current[:len(previous)] == previous
    history = adapter.requests[-1]["history"]
    assert _tool_pairs(history) == [
        ("Bash", "first", True),
        ("TaskStop", "stop-first", True),
        ("TaskStop", "repeat", False),
        ("Bash", "second", True),
        ("TaskStop", "guess", False),
        ("TaskStop", "stop-second", True),
    ]
    assert [t.splitlines()[0] for t in _user_texts(history) if t.startswith("[Background")] == [
        "[Background Bash Completed: bg-1]",
        "[Background Bash Completed: bg-2]",
    ]


def test_oneshot_stops_only_unneeded_bash_and_waits_for_long_test(tmp_path, monkeypatch):
    cfg, _ = _write_models_yaml(tmp_path)
    release = tmp_path / "release"
    adapter = _ScriptedAdapter(
        [
            _tool_call("service", "Bash", {"command": "sleep 3600", "timeout": 1}),
            _tool_call(
                "tests",
                "Bash",
                {
                    "command": shell_command(
                        "while [ ! -f release ]; do sleep 0.1; done; echo suite-passed",
                        "while (!(Test-Path release)) { Start-Sleep -Milliseconds 100 }; echo suite-passed",
                    ),
                    "timeout": 1,
                    "background_timeout": 7200,
                },
            ),
            _tool_call("end", "TaskStop", {"task_id": "bg-1"}),
            _reply("waiting for tests"),
            _reply("tests passed"),
        ]
    )
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: adapter)

    async def run():
        rt = AgentRuntime.open(RuntimeSpec(config_path=cfg, cwd=tmp_path))
        try:
            rt.submit("run tests and stop temporary service")
            waiter = asyncio.create_task(rt.wait_for_completion())
            await _wait_idle(rt, lambda: not rt.turn_running)
            assert all("TaskStop" in request["tool_names"] for request in adapter.requests)
            stopped = rt.get_background_command("bg-1")
            assert stopped.status == "stopped" and not stopped.terminated_by_user
            with pytest.raises(ProcessLookupError):
                probe_pid(stopped.pid)
            assert not waiter.done()
            running = rt.get_background_command("bg-2")
            assert running.status == "running" and running.hard_timeout_seconds == 7200
            release.touch()
            outcome = await waiter
            assert outcome.ok and outcome.reply == "tests passed"
            assert not rt.has_background_work
            assert len(adapter.requests) == 5
            latest = adapter.requests[-1]
            assert "TaskStop" in latest["tool_names"]
            assert _tool_pairs(latest["history"])[-1] == ("TaskStop", "end", True)
            assert "suite-passed" in _user_texts(latest["history"])[-1]
        finally:
            await rt.close()

    asyncio.run(asyncio.wait_for(run(), timeout=15))


def test_oneshot_ambiguous_background_decision_keeps_running_until_cancel(tmp_path, monkeypatch):
    cfg, _ = _write_models_yaml(tmp_path)
    adapter = _ScriptedAdapter([
        _tool_call("slow", "Bash", {"command": "sleep 3600", "timeout": 1}),
        _tool_call("bad", "TaskStop", {"task_id": "bg-1", "extra": "maybe"}),
        _tool_call("wrong", "TaskStop", {"task_id": "bg-9"}),
        _reply("stop bg-1"),
    ])
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: adapter)

    async def run():
        rt = AgentRuntime.open(RuntimeSpec(config_path=cfg, cwd=tmp_path))
        try:
            rt.submit("run a command")
            waiter = asyncio.create_task(rt.wait_for_completion())
            await _wait_idle(rt, lambda: not rt.turn_running)
            assert rt.get_background_command("bg-1").status == "running"
            assert _tool_pairs(adapter.requests[-1]["history"])[-2:] == [
                ("TaskStop", "bad", False), ("TaskStop", "wrong", False),
            ]
            assert not waiter.done()
            rt.stop()
            outcome = await waiter
            assert not outcome.ok and outcome.error.code == "turn_cancelled"
        finally:
            await rt.close()

    asyncio.run(asyncio.wait_for(run(), timeout=15))


def test_background_delivery_oneshot_waits_and_goal_waits_before_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One-shot waits for background Bash before returning; Goal waits before running checks."""
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg_path, _ = _write_models_yaml(tmp_path)

    # 1. One-shot Runtime waits for background Bash completion before returning.
    store1 = SessionStore(tmp_path / "store1")
    adapter1 = _ScriptedAdapter(
        [
            _tool_call(
                "b1",
                "Bash",
                {
                    "command": shell_command(
                        "sleep 1.2; echo finished > bg_out.txt",
                        "Start-Sleep -Milliseconds 1200; Set-Content -Encoding ascii bg_out.txt finished",
                    ),
                    "timeout": 1,
                },
            ),
            _reply("started background"),
            _reply("final summary after bg"),
        ]
    )
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: adapter1)

    async def _run_oneshot() -> Any:
        rt = AgentRuntime.open(
            RuntimeSpec(
                capabilities=ONESHOT_CAPABILITIES,
                config_path=cfg_path,
                cwd=ws,
                store=store1,
            )
        )
        try:
            rt.submit("run slow job")
            return await rt.wait_for_completion()
        finally:
            await rt.close()

    outcome = asyncio.run(_run_oneshot())
    assert outcome.ok is True
    assert outcome.reply == "final summary after bg"
    assert (ws / "bg_out.txt").read_text(encoding="utf-8").strip() == "finished"
    assert store1.get_session_meta(outcome.session_id).turn_count == 2

    # 2. Goal waits for background Bash delivery before running deterministic --check.
    ws2 = tmp_path / "ws2"
    ws2.mkdir()
    store2 = SessionStore(tmp_path / "store2")
    adapter2 = _ScriptedAdapter(
        [
            _tool_call(
                "b2",
                "Bash",
                {
                    "command": shell_command(
                        "sleep 1.2; echo ready > marker.txt",
                        "Start-Sleep -Milliseconds 1200; Set-Content -Encoding ascii marker.txt ready",
                    ),
                    "timeout": 1,
                },
            ),
            _reply("launched bg work"),
            _reply("bg work delivered"),
        ]
    )
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: adapter2)

    async def _run_goal() -> Any:
        rt = AgentRuntime.open(
            RuntimeSpec(
                capabilities=ONESHOT_CAPABILITIES,
                config_path=cfg_path,
                cwd=ws2,
                store=store2,
            )
        )
        try:
            rt.start_goal(
                "produce marker",
                GoalCriteria(checks=("test -f marker.txt",), reviewer=False),
                GoalBudget(max_rounds=2, max_stalls=2, max_duration_seconds=30),
            )
            return await rt.wait_for_completion()
        finally:
            await rt.close()

    goal_outcome = asyncio.run(_run_goal())
    assert goal_outcome.ok is True
    assert goal_outcome.goal is not None and goal_outcome.goal.status == "achieved"
    assert goal_outcome.goal.completed_rounds == 1
    assert "TaskStop" not in adapter2.requests[1]["tool_names"]
    assert store2.get_session_meta(goal_outcome.session_id).turn_count == 2

    # 3. Subagent background completion in one-shot Runtime waits and delivers before returning.
    ws3 = tmp_path / "ws3"
    ws3.mkdir()
    store3 = SessionStore(tmp_path / "store3")
    adapter3 = _ScriptedAdapter([_reply("subagent kicked off"), _reply("subagent result merged")])
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: adapter3)

    async def _run_subagent_oneshot() -> Any:
        rt = AgentRuntime.open(
            RuntimeSpec(
                capabilities=ONESHOT_CAPABILITIES,
                config_path=cfg_path,
                cwd=ws3,
                store=store3,
            )
        )
        mgr = rt._state.binding.background_manager()
        assert mgr is not None
        mgr.start_subagent("sub-1")

        async def _finish_subagent_later() -> None:
            await asyncio.sleep(0.15)
            mgr.finish_subagent(
                "sub-1",
                "explore",
                "finished",
                {"reply": "found target file"},
                deliver=True,
            )

        finisher = asyncio.create_task(_finish_subagent_later())
        try:
            rt.submit("start subagent work")
            outcome_sub = await rt.wait_for_completion()
            await finisher
            return outcome_sub
        finally:
            await rt.close()

    sub_outcome = asyncio.run(_run_subagent_oneshot())
    assert sub_outcome.ok is True
    assert sub_outcome.reply == "subagent result merged"
    assert "sub-1" in _user_texts(adapter3.requests[1]["history"])[-1]
    assert store3.get_session_meta(sub_outcome.session_id).turn_count == 2


def test_background_rollback_before_and_after_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Notification requeues and pauses on both pre-claim key failure and post-claim stream fail."""
    ws = tmp_path / "ws"
    ws.mkdir()
    entry = _make_entry(tmp_path)
    adapter = _ScriptedAdapter(
        [
            SnowError("model_request_failed", "post-claim boom"),
            _reply("delivered cleanly"),
        ]
    )
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: adapter)

    async def _run() -> None:
        rt = AgentRuntime.open(
            RuntimeSpec(
                capabilities=INTERACTIVE_CAPABILITIES,
                entry=entry,
                cwd=ws,
                use_persistence=False,
            )
        )
        try:
            mgr = rt._state.binding.background_manager()
            assert mgr is not None
            notif = BackgroundNotification(
                command_id="bg-rb",
                command="echo rb",
                pid=123,
                exit_code=0,
                stdout="rb\n",
                stderr="",
                timed_out=False,
                truncated=False,
                note=None,
                duration_ms=5,
                seq=rt._state.inputs.inbox.allocate_seq(),
            )
            # Case A: pre-claim failure (missing API key) requeues and pauses notifications.
            entry.api_key_path.unlink()
            with mgr._lock:
                mgr._pending_deliveries.append(notif)
            mgr._notify_subscribers("completed", notif)
            await _wait_idle(rt, lambda: not rt.turn_running)
            assert rt.snapshot().notifications_paused is True
            assert len(mgr.pending_deliveries()) == 1

            # Case B: post-claim failure (adapter raises) rolls back into mgr and pauses again.
            entry.api_key_path.write_text("fake-runtime-key\n", encoding="utf-8")
            rt.resume_inbox()
            await _wait_idle(rt, lambda: not rt.turn_running)
            assert rt.snapshot().notifications_paused is True
            assert len(mgr.pending_deliveries()) == 1

            # Final resume delivers cleanly once!
            rt.resume_inbox()
            await _wait_idle(
                rt, lambda: not rt.turn_running and not mgr.has_pending_deliveries
            )
            assert len(adapter.requests) == 2
        finally:
            await rt.close()

    asyncio.run(_run())


# ---- Scenario 6: Model quota after paired tools (steer, switch model, disk resume) ----


def test_quota_after_paired_tool_switch_model_and_disk_resume_keeps_single_tool_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Completed tool runs ONCE across quota pause, model switch and disk reload."""
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg_path, _ = _write_models_yaml(tmp_path)
    store = SessionStore(tmp_path / "store")
    tool_runs = 0

    tools = build_root_tools(ws, model_config_path=cfg_path, interactive=True)
    orig_exec = tools.execute

    def _counting_exec(name: str, params: dict[str, Any]) -> dict[str, Any]:
        nonlocal tool_runs
        if name == "Write":
            tool_runs += 1
        return orig_exec(name, params)

    tools.execute = _counting_exec  # type: ignore[method-assign]

    # Step 1: Tool runs once, then quota pauses (window with no retry_at -> immediate pause).
    entry_m1 = _make_entry(tmp_path, "m1")
    adapter = _ScriptedAdapter(
        [
            _tool_call("w1", "Write", {"file_path": "once.txt", "content": "one\n"}),
            ModelLimitError(LimitSignal(kind="window", retry_at=None), entry_m1, 429),
            _reply("finished on m2"),
        ]
    )
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: adapter)

    async def _run_first() -> str:
        rt = AgentRuntime.open(
            RuntimeSpec(
                capabilities=INTERACTIVE_CAPABILITIES,
                config_path=cfg_path,
                cwd=ws,
                store=store,
                tools=tools,
            )
        )
        try:
            rt.submit("write once.txt")
            await _wait_idle(rt, lambda: not rt.turn_running)
            assert tool_runs == 1
            assert rt.request_paused is True
            assert rt.pending_request is not None
            sid = rt.session_id
            assert sid is not None
            # Switch model while paused -> clears old deadline/budget, preserves pending request.
            m2 = next(e for e in rt.entries if e.id == "m2")
            sw = rt.switch_model(m2, None, remember_default=False)
            assert sw.changed is True
            assert rt.pending_request is not None
            assert rt.pending_request.recovery.retry_at is None
            assert rt.pending_request.recovery.short_attempts == 0
            return sid
        finally:
            await rt.close()

    sid = asyncio.run(_run_first())
    assert store.load_session(sid).pending is not None

    # Step 2: Reopen from disk and resume -> finishes WITHOUT re-running Write tool!
    async def _run_disk_resume() -> Any:
        rt2 = AgentRuntime.open(
            RuntimeSpec(
                capabilities=ONESHOT_CAPABILITIES,
                config_path=cfg_path,
                cwd=ws,
                session_id=sid,
                store=store,
            )
        )
        try:
            rt2.retry_request()
            return await rt2.wait_for_completion()
        finally:
            await rt2.close()

    resumed_outcome = asyncio.run(_run_disk_resume())
    assert resumed_outcome.ok is True
    assert resumed_outcome.reply == "finished on m2"
    assert tool_runs == 1
    assert store.load_session(sid).pending is None
    assert store.get_session_meta(sid).turn_count == 1

    # Step 3: Short quota wait after paired tool -> mid-wait Steer interrupts wait immediately
    # and finishes WITHOUT re-running Write!
    ws_wait = tmp_path / "ws_wait"
    ws_wait.mkdir()
    wait_writes = 0
    tools_wait = build_root_tools(ws_wait, model_config_path=cfg_path, interactive=True)
    orig_wait_exec = tools_wait.execute

    def _count_wait_write(name: str, params: dict[str, Any]) -> dict[str, Any]:
        nonlocal wait_writes
        if name == "Write":
            wait_writes += 1
        return orig_wait_exec(name, params)

    tools_wait.execute = _count_wait_write  # type: ignore[method-assign]
    adapter_wait = _ScriptedAdapter(
        [
            _tool_call("w2", "Write", {"file_path": "short.txt", "content": "ok\n"}),
            ModelLimitError(
                LimitSignal(kind="minute", retry_at=time.time() + 30.0), entry_m1, 429
            ),
            _reply("steered past wait"),
        ]
    )
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: adapter_wait)

    async def _run_short_wait_steer() -> None:
        waiting = asyncio.Event()
        rt = AgentRuntime.open(
            RuntimeSpec(
                capabilities=INTERACTIVE_CAPABILITIES,
                config_path=cfg_path,
                cwd=ws_wait,
                use_persistence=False,
                tools=tools_wait,
            )
        )
        rt.subscribe(
            lambda ev: waiting.set()
            if isinstance(ev, TurnEventObserved)
            and isinstance(ev.event, ModelRecoveryWait)
            and ev.event.recovery is not None
            else None
        )
        try:
            started = time.monotonic()
            rt.submit("write short.txt")
            await asyncio.wait_for(waiting.wait(), timeout=5.0)
            rt.submit("try now with steer", delivery="steer")
            await _wait_idle(rt, lambda: not rt.turn_running, timeout=3.0)
            assert time.monotonic() - started < 5.0
            assert wait_writes == 1
            assert "try now with steer" in _user_texts(adapter_wait.requests[-1]["history"])
        finally:
            await rt.close()
            tools_wait.close()

    asyncio.run(_run_short_wait_steer())


# ---- Scenario 7: Plan interactions, stale request_id rejection, close unblocks ----


def test_plan_interaction_approve_feedback_stale_id_and_close_unblocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Valid request_id resolves/elevates; non-interactive hides tools; close unblocks."""
    ws = tmp_path / "ws"
    ws.mkdir()
    entry = _make_entry(tmp_path)

    # 1. Non-interactive refuses Plan mode and never exposes interactive tools.
    rt_oneshot = AgentRuntime.open(
        RuntimeSpec(
            capabilities=ONESHOT_CAPABILITIES,
            entry=entry,
            cwd=ws,
            use_persistence=False,
        )
    )
    try:
        with pytest.raises(SnowError) as exc:
            rt_oneshot.set_mode(PLAN)
        assert exc.value.code == "invalid_arguments"
        names = {s["name"] for s in rt_oneshot._state.binding.tools.schemas()}
        assert not (names & {QUESTION_TOOL, PLAN_TOOL})
    finally:
        rt_oneshot.close_sync()

    # 2. Interactive Plan flow: AskUserQuestion -> SubmitPlan(revise) -> stale id rejected ->
    #    SubmitPlan(execute) switches to AUTO before waking tool -> Write succeeds in same turn!
    q_args = {
        "questions": [
            {
                "header": "DB",
                "question": "Pick storage?",
                "options": [
                    {"label": "SQLite", "description": "Local file"},
                    {"label": "JSON", "description": "Plain file"},
                ],
            }
        ]
    }
    plan_args = {"plan": "# Plan\nWrite out.txt", "suggested_path": "plan.md"}
    adapter = _ScriptedAdapter(
        [
            _tool_call("q1", QUESTION_TOOL, q_args),
            _tool_call("p1", PLAN_TOOL, plan_args),
            _tool_call("p2", PLAN_TOOL, plan_args),
            _tool_call("w1", "Write", {"file_path": "out.txt", "content": "approved\n"}),
            _reply("implemented after approval"),
        ]
    )
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: adapter)

    async def _run_plan() -> None:
        requests: list[Any] = []
        rt = AgentRuntime.open(
            RuntimeSpec(
                capabilities=INTERACTIVE_CAPABILITIES,
                entry=entry,
                cwd=ws,
                use_persistence=False,
            )
        )
        rt.subscribe(
            lambda ev: requests.append(ev.request) if isinstance(ev, InteractionRequested) else None
        )
        try:
            rt.set_mode(PLAN)
            assert rt.mode == PLAN
            rt.submit("plan out.txt")

            # Answer AskUserQuestion; wrong id is ignored.
            await _wait_idle(rt, lambda: len(requests) == 1)
            assert rt.respond_interaction(requests[0].id + 999, {"answers": []}) is False
            assert rt.respond_interaction(
                requests[0].id,
                {"answers": [{"header": "DB", "question": "Pick storage?", "answer": ["SQLite"]}]},
            ) is True

            # First SubmitPlan -> revise stays in PLAN mode.
            await _wait_idle(rt, lambda: len(requests) == 2)
            assert rt.respond_interaction(
                requests[1].id, {"decision": "revise", "feedback": "add details"}
            ) is True
            assert rt.mode == PLAN

            # Second SubmitPlan -> wrong request_id with execute MUST NOT switch to AUTO!
            await _wait_idle(rt, lambda: len(requests) == 3)
            assert rt.respond_interaction(requests[2].id + 1, {"decision": "execute"}) is False
            assert rt.mode == PLAN
            # Valid request_id with execute switches to AUTO before waking tool -> Write succeeds!
            assert rt.respond_interaction(requests[2].id, {"decision": "execute"}) is True
            assert rt.mode == AUTO

            await _wait_idle(rt, lambda: not rt.turn_running)
            assert (ws / "out.txt").read_text(encoding="utf-8") == "approved\n"
        finally:
            await rt.close()

    asyncio.run(_run_plan())

    # 3. SubmitPlan(save) also elevates mode to AUTO before waking the tool so Write succeeds.
    adapter_save = _ScriptedAdapter(
        [
            _tool_call("ps1", PLAN_TOOL, plan_args),
            _tool_call("ws1", "Write", {"file_path": "plan.md", "content": "# Saved Plan\n"}),
            _reply("saved plan only"),
        ]
    )
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: adapter_save)

    async def _run_plan_save() -> None:
        reqs: list[Any] = []
        rt = AgentRuntime.open(
            RuntimeSpec(
                capabilities=INTERACTIVE_CAPABILITIES,
                entry=entry,
                cwd=ws,
                use_persistence=False,
            )
        )
        rt.subscribe(
            lambda ev: reqs.append(ev.request) if isinstance(ev, InteractionRequested) else None
        )
        try:
            rt.set_mode(PLAN)
            rt.submit("save plan")
            await _wait_idle(rt, lambda: len(reqs) == 1)
            ok = rt.respond_interaction(
                reqs[0].id, {"decision": "save", "path": "plan.md"}
            )
            assert ok is True
            assert rt.mode == AUTO
            await _wait_idle(rt, lambda: not rt.turn_running)
            assert (ws / "plan.md").read_text(encoding="utf-8") == "# Saved Plan\n"
        finally:
            await rt.close()

    asyncio.run(_run_plan_save())

    # 4. Closing while parked on AskUserQuestion unblocks cleanly with zero hanging threads.
    adapter_park = _ScriptedAdapter([_tool_call("q_hang", QUESTION_TOOL, q_args)])
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: adapter_park)

    async def _run_close_parked() -> None:
        parked = asyncio.Event()
        rt = AgentRuntime.open(
            RuntimeSpec(
                capabilities=INTERACTIVE_CAPABILITIES,
                entry=entry,
                cwd=ws,
                use_persistence=False,
            )
        )
        rt.subscribe(lambda ev: parked.set() if isinstance(ev, InteractionRequested) else None)
        rt.set_mode(PLAN)
        rt.submit("ask and close")
        await asyncio.wait_for(parked.wait(), timeout=5.0)
        await asyncio.wait_for(rt.close(), timeout=5.0)
        assert rt.closed is True

    asyncio.run(_run_close_parked())


# ---- Scenario 8: Goal check failure short-circuit, verify resume, steering, CLI error ----


def test_goal_check_short_circuit_verify_resume_and_steering_at_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Check failure skips reviewer; verify-phase resume skips Worker; pending steering pauses."""
    ws = tmp_path / "ws"
    ws.mkdir()
    entry = _make_entry(tmp_path)
    reviewer_calls = 0

    def _rev_factory(rev_entry: Any, rev_tools: Any, **_kw: Any) -> Any:
        nonlocal reviewer_calls
        reviewer_calls += 1

        class _Rev:
            entry = rev_entry

            async def run_turn(self, _p: str, _k: str) -> AsyncIterator[Any]:
                yield TurnFinished(
                    json.dumps({"verdict": "achieved", "summary": "ok", "gaps": []}), ()
                )

            def cancel(self) -> None:
                pass

        return _Rev()

    # 1. Check fails on round 1 -> reviewer NOT called; round 2 passes -> reviewer called once.
    adapter = _ScriptedAdapter(
        [
            _reply("round 1 did not create file"),
            _tool_call("w1", "Write", {"file_path": "ok.txt", "content": "ok\n"}),
            _reply("round 2 created file"),
        ]
    )
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: adapter)

    async def _run_short_circuit() -> None:
        rt = AgentRuntime.open(
            RuntimeSpec(
                capabilities=INTERACTIVE_CAPABILITIES,
                entry=entry,
                cwd=ws,
                use_persistence=False,
                reviewer_session_factory=_rev_factory,
            )
        )
        try:
            rt.start_goal(
                "create ok.txt",
                GoalCriteria(checks=("test -f ok.txt",), reviewer=True),
                GoalBudget(max_rounds=3, max_stalls=3, max_duration_seconds=30),
            )
            await _wait_idle(
                rt,
                lambda: not rt.turn_running
                and rt.snapshot().goal is not None
                and rt.snapshot().goal.status == "achieved",
            )
            assert reviewer_calls == 1
            assert rt.snapshot().goal.completed_rounds == 2
        finally:
            await rt.close()

    asyncio.run(_run_short_circuit())

    # 2. Pause during check phase -> resume runs verification without repeating Worker;
    #    steering added during check prevents premature achieve and triggers budget pause.
    ws2 = tmp_path / "ws2"
    ws2.mkdir()
    adapter2 = _ScriptedAdapter([_reply("worker ran once")])
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: adapter2)

    async def _run_verify_pause_and_steering() -> None:
        in_check = asyncio.Event()
        rt = AgentRuntime.open(
            RuntimeSpec(
                capabilities=INTERACTIVE_CAPABILITIES,
                entry=entry,
                cwd=ws2,
                use_persistence=False,
            )
        )
        rt.subscribe(
            lambda ev: in_check.set()
            if isinstance(ev, GoalEventObserved) and isinstance(ev.event, GoalCheckStarted)
            else None
        )
        try:
            rt.start_goal(
                "verify pause test",
                GoalCriteria(
                    checks=(
                        shell_command(
                            "sleep 0.4; true",
                            "Start-Sleep -Milliseconds 400; exit 0",
                        ),
                    ),
                    reviewer=False,
                ),
                GoalBudget(max_rounds=1, max_stalls=2, max_duration_seconds=30),
            )
            await asyncio.wait_for(in_check.wait(), timeout=5.0)
            rt.pause_goal()
            await _wait_idle(rt, lambda: not rt.turn_running)
            assert rt.snapshot().goal.status == "paused"
            assert len(adapter2.requests) == 1

            # Resume in verify phase (no intervention) and enqueue steering mid-check ->
            # Worker does NOT repeat, check passes, pending steering hits max_rounds budget!
            in_check.clear()
            rt.resume_goal()
            await asyncio.wait_for(in_check.wait(), timeout=5.0)
            rt.submit("one more tweak")
            await _wait_idle(rt, lambda: not rt.turn_running)
            assert len(adapter2.requests) == 1  # Worker did NOT re-run
            snap = rt.snapshot().goal
            assert snap.status == "paused"
            assert snap.stop_reason == STOP_STEERING_AT_BUDGET
        finally:
            await rt.close()

    asyncio.run(_run_verify_pause_and_steering())

    # 3. Non-interactive goal hitting max_rounds maps to goal_max_rounds_reached + failed status.
    ws3 = tmp_path / "ws3"
    ws3.mkdir()
    adapter3 = _ScriptedAdapter([_reply("still missing")])
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: adapter3)

    async def _run_cli_fail() -> Any:
        rt = AgentRuntime.open(
            RuntimeSpec(
                capabilities=ONESHOT_CAPABILITIES,
                entry=entry,
                cwd=ws3,
                use_persistence=False,
            )
        )
        try:
            rt.start_goal(
                "fail budget",
                GoalCriteria(checks=("false",), reviewer=False),
                GoalBudget(max_rounds=1, max_stalls=2, max_duration_seconds=30),
            )
            return await rt.wait_for_completion()
        finally:
            await rt.close()

    out = asyncio.run(_run_cli_fail())
    assert out.ok is False and out.error is not None
    assert out.error.code == "goal_max_rounds_reached"
    assert out.error.details["goal"]["status"] == "failed"


# ---- Scenario 9: Persist failure, locked resume target, stale notification, idempotent close ----


def test_persist_failure_separates_execution_from_save_without_rerunning_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Disk failure reports session_persist_failed without re-running completed tools."""
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg_path, _ = _write_models_yaml(tmp_path)
    store = SessionStore(tmp_path / "store")
    write_count = 0

    tools = build_root_tools(ws, model_config_path=cfg_path, interactive=False)
    orig_exec = tools.execute

    def _count_write(name: str, params: dict[str, Any]) -> dict[str, Any]:
        nonlocal write_count
        if name == "Write":
            write_count += 1
        return orig_exec(name, params)

    tools.execute = _count_write  # type: ignore[method-assign]
    adapter = _ScriptedAdapter(
        [
            _tool_call("w1", "Write", {"file_path": "side_effect.txt", "content": "done\n"}),
            _reply("completed side effect"),
        ]
    )
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: adapter)

    async def _run() -> None:
        events: list[RuntimeEvent] = []
        rt = AgentRuntime.open(
            RuntimeSpec(
                capabilities=ONESHOT_CAPABILITIES,
                config_path=cfg_path,
                cwd=ws,
                store=store,
                tools=tools,
            )
        )
        rt.subscribe(events.append)

        def _boom(*_a: Any, **_kw: Any) -> Any:
            raise SnowError("session_persist_failed", "disk full")

        rt._state.binding.persistence.commit_finished_turn = _boom
        try:
            rt.submit("create side_effect.txt")
            outcome = await rt.wait_for_completion()
            assert outcome.ok is False
            assert outcome.executed is True
            assert outcome.reply == "completed side effect"
            assert outcome.persist_error is not None
            assert outcome.persist_error.code == "session_persist_failed"
            assert write_count == 1
            assert (ws / "side_effect.txt").read_text(encoding="utf-8") == "done\n"
            assert any(isinstance(e, TurnPersistenceFailed) for e in events)
            assert not any(isinstance(e, TurnCommitted) for e in events)
        finally:
            await rt.close()
            tools.close()

    asyncio.run(_run())


def test_locked_resume_target_stale_notifications_and_idempotent_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Locked resume keeps original session; stale callbacks ignored; close idempotent."""
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg_path, _ = _write_models_yaml(tmp_path)
    store = SessionStore(tmp_path / "store")
    cfg = ModelsConfig(
        entries=(_make_entry(tmp_path, "m1"),),
        default_id="m1",
        config_path=cfg_path,
    )

    # Seed saved session B on disk.
    opened_b = open_or_resume_session(
        config=cfg, model_id="m1", cwd=str(ws), session_id=None,
        continue_latest=False, mode="chat", store=store,
    )
    sid_b = opened_b.session_id
    opened_b.controller.commit_finished_turn(
        None, user_text="from B", reply="reply B", files=(),
        entry=opened_b.entry, thinking=None,
    )
    opened_b.controller.close()

    adapter = _ScriptedAdapter(
        [
            _reply("reply A1"),
            _reply("reply A2"),
            _tool_call("bg1", "Bash", {"command": "sleep 30", "timeout": 1}),
            _reply("started long bg"),
        ]
    )
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: adapter)

    async def _run() -> None:
        rt = AgentRuntime.open(
            RuntimeSpec(
                capabilities=INTERACTIVE_CAPABILITIES,
                config_path=cfg_path,
                cwd=ws,
                store=store,
            )
        )
        lock_b = SessionLock(sid_b, base_dir=store.base_dir)
        lock_b.acquire(mode="chat")
        try:
            rt.submit("hello A1")
            await _wait_idle(rt, lambda: not rt.turn_running)
            sid_a = rt.session_id
            assert sid_a is not None
            old_gen = rt._state.activity.generation

            # Attempt to resume locked session B -> fails with session_in_use; A remains usable!
            with pytest.raises(SnowError) as exc:
                await rt.switch_to_resumed(sid_b)
            assert exc.value.code == "session_in_use"
            assert rt.session_id == sid_a

            rt.submit("hello A2")
            await _wait_idle(rt, lambda: not rt.turn_running)
            assert store.get_session_meta(sid_a).turn_count == 2

            # Switch to a fresh session; stale callback & transcript write from old_gen are ignored!
            info_new = await rt.switch_to_new()
            assert info_new.session_id != sid_a
            stale_notif = BackgroundNotification(
                command_id="bg-stale", command="echo stale", pid=1, exit_code=0,
                stdout="stale", stderr="", timed_out=False, truncated=False,
                note=None, duration_ms=1, seq=1,
            )
            rt._turn_loop.handle_background_event(old_gen, "completed", stale_notif)
            assert rt.turn_running is False
            assert rt.save_turn_transcript(sid_a, 1, "stale view", generation=old_gen) is False

            # Start a long background Bash command, then close twice (idempotent).
            rt.submit("spawn sleeper")
            await _wait_idle(rt, lambda: not rt.turn_running)
            assert rt.snapshot().background_running_count == 1
            sid_new = rt.session_id

            await rt.close()
            await rt.close()  # second close is a clean no-op
            assert rt.closed is True
            assert rt.snapshot().background_running_count == 0
            # Verify lock on sid_new was released.
            check_lock = SessionLock(sid_new, base_dir=store.base_dir)
            check_lock.acquire(mode="run")
            check_lock.release()
        finally:
            lock_b.release()
            await rt.close()

    asyncio.run(_run())


def test_session_switch_clears_inbox_and_notification_pauses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Switching to a new or saved session clears both delivery pause flags."""
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg_path, _ = _write_models_yaml(tmp_path)
    store = SessionStore(tmp_path / "store")
    adapter = _ScriptedAdapter([_reply("reply A1")])
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: adapter)

    async def _run() -> None:
        rt = AgentRuntime.open(
            RuntimeSpec(
                capabilities=INTERACTIVE_CAPABILITIES,
                config_path=cfg_path,
                cwd=ws,
                store=store,
            )
        )
        try:
            rt.submit("hello A1")
            await _wait_idle(rt, lambda: not rt.turn_running)
            sid_a = rt.session_id
            assert sid_a is not None

            switches = (rt.switch_to_new, lambda: rt.switch_to_resumed(sid_a))
            for switch in switches:
                rt._state.inputs.inbox_paused = True
                rt._state.inputs.notifications_paused = True
                await switch()
                snap = rt.snapshot()
                assert snap.inbox_paused is False
                assert snap.notifications_paused is False
        finally:
            await rt.close()

    asyncio.run(_run())


def test_side_questions_have_independent_tools_history_and_background(tmp_path, monkeypatch):
    config, _ = _write_models_yaml(tmp_path)
    store = SessionStore(tmp_path / "store")
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "example.txt").write_text("side-only-file-data")
    main = _ScriptedAdapter([_reply("primary answer"), _reply("ordinary answer")])
    first = _ScriptedAdapter(
        [
            _tool_call("read1", "Read", {"file_path": "example.txt"}),
            _tool_call(
                "bash1",
                "Bash",
                {
                    "command": shell_command(
                        "sleep 1.3; echo side-only-result",
                        "Start-Sleep -Milliseconds 1300; echo side-only-result",
                    ),
                    "timeout": 1,
                },
            ),
            _reply("waiting for command"),
            _reply("independent answer"),
        ]
    )
    second = _ScriptedAdapter([
        _tool_call("bash2", "Bash", {"command": "touch forbidden"}),
        _reply("plan answer"),
    ])
    adapters = iter((main, first, second))
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: next(adapters))

    async def scenario():
        runtime = AgentRuntime.open(RuntimeSpec(
            capabilities=INTERACTIVE_CAPABILITIES, config_path=config, cwd=ws, store=store,
        ))
        events = []
        runtime.subscribe(events.append)
        try:
            runtime.submit("original task password: secretvalue")
            await _wait_idle(runtime, lambda: not runtime.turn_running)
            observed = []
            task = runtime.ask_side("side-only-question", observed.append)
            outcome = await asyncio.wait_for(task, 10)
            assert outcome.ok and outcome.reply == "independent answer"
            assert len(first.requests) == 4
            context = str(first.requests[0]["history"])
            assert "original task" in context and "primary answer" in context
            assert "secretvalue" not in context
            assert "side-only-file-data" in str(first.requests[1]["history"])
            assert "side-only-result" in str(first.requests[-1]["history"])
            assert {"Bash", "Read"} <= set(first.requests[0]["tool_names"])
            assert "side-only" not in str(events)
            assert runtime.snapshot().turn_count == 1
            assert not runtime.snapshot().pending_items
            runtime.set_mode(PLAN)
            result = await runtime.ask_side("check plan", observed.append)
            assert result.ok
            assert "Bash" not in second.requests[0]["tool_names"]
            assert "tool_not_allowed" in str(second.requests[1]["history"])
            assert not (ws / "forbidden").exists()
            assert "side-only" not in str(second.requests)
            runtime.submit("ordinary message")
            await _wait_idle(runtime, lambda: not runtime.turn_running)
            assert "side-only" not in str(main.requests)
            assert "independent answer" not in str(main.requests)
            assert store.get_session_meta(runtime.session_id).turn_count == 2
        finally:
            await runtime.close()

    asyncio.run(scenario())


def test_side_question_during_stream_sees_no_queue_or_thinking(tmp_path, monkeypatch):
    config, _ = _write_models_yaml(tmp_path)
    main = _ScriptedAdapter([
        [AdapterThinkingDelta("hidden-trace"), ThinkingEnded(), *_reply("visible-progress")],
        _reply("next reply"),
    ])
    side = _ScriptedAdapter([_reply("isolated-reply")])
    adapters = iter((main, side))
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: next(adapters))

    async def scenario():
        runtime = AgentRuntime.open(RuntimeSpec(
            capabilities=INTERACTIVE_CAPABILITIES, config_path=config, cwd=tmp_path,
        ))
        streaming = asyncio.Event()
        release = asyncio.Event()

        def pause(event):
            if isinstance(event, TurnEventObserved) and runtime.snapshot().streaming_text:
                streaming.set()
                return release.wait()

        runtime.subscribe(pause)
        try:
            runtime.submit("started-task")
            await asyncio.wait_for(streaming.wait(), 5)
            queued = runtime.submit("not-sent-yet").item
            result = await asyncio.wait_for(runtime.ask_side("why?", lambda _: None), 5)
            assert result.ok and result.reply == "isolated-reply"
            context = str(side.requests[0]["history"])
            assert "started-task" in context and "visible-progress" in context
            assert "hidden-trace" not in context and "not-sent-yet" not in context
            assert runtime.snapshot().pending_items == (queued,)
            assert runtime.turn_running
            release.set()
            await _wait_idle(runtime, lambda: len(main.requests) == 2 and not runtime.turn_running)
            assert "isolated-reply" not in str(main.requests)
        finally:
            release.set()
            await runtime.close()

    asyncio.run(scenario())


def test_buddy_write_tools_plan_and_background_reply(tmp_path, snow_config, monkeypatch):
    from snow_agent.core.agent_buddies import manage_buddies

    config, _ = _write_models_yaml(tmp_path)
    ws = tmp_path / "workspace"
    ws.mkdir()
    manage_buddies("add", name="helper", tools=("Write", "Edit", "Bash", "Read"))
    auto = _ScriptedAdapter(
        [
            _tool_call("write", "Write", {"file_path": "result.txt", "content": "before"}),
            _tool_call(
                "edit",
                "Edit",
                {
                    "file_path": "result.txt",
                    "old_string": "before",
                    "new_string": "after",
                },
            ),
            _tool_call(
                "bash",
                "Bash",
                {
                    "command": shell_command(
                        "sleep 1.3; cat result.txt",
                        "Start-Sleep -Milliseconds 1300; Get-Content result.txt",
                    ),
                    "timeout": 1,
                },
            ),
            _reply("intermediate answer"),
            _reply("final result"),
        ]
    )
    plan = _ScriptedAdapter([
        _tool_call("write2", "Write", {"file_path": "blocked.txt", "content": "blocked"}),
        _tool_call("bash2", "Bash", {"command": "touch forbidden"}),
        _reply("plan result"),
    ])
    adapters = iter((_ScriptedAdapter([]), auto, plan))
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: next(adapters))

    async def scenario():
        runtime = AgentRuntime.open(RuntimeSpec(
            capabilities=INTERACTIVE_CAPABILITIES, config_path=config,
            cwd=ws, use_persistence=False,
        ))
        app = tui.AgentTuiApp(runtime=runtime)
        async with app.run_test(size=(100, 32)) as pilot:
            app.execute_command("/buddy helper")
            app.execute_command("/ask run it")
            await wait_until(lambda: not app._side.active, pilot, timeout=10)
            assert (ws / "result.txt").read_text() == "after"
            assert set(auto.requests[0]["tool_names"]) == {"Write", "Edit", "Bash", "Read"}
            assert len(auto.requests) == 5
            await pilot.press("ctrl+o")
            rendered = transcript(app)
            assert rendered.count("final result") == 1
            assert "intermediate answer" not in rendered and "result.txt" not in rendered
            runtime.set_mode(PLAN)
            app.execute_command("/ask check plan")
            await wait_until(lambda: "plan result" in transcript(app), pilot)
            assert plan.requests[0]["tool_names"] == ["Read"]
            assert "tool_not_allowed" in str(plan.requests[-1]["history"])
            assert not (ws / "blocked.txt").exists() and not (ws / "forbidden").exists()

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel", [True, False])
def test_buddy_stops_bash_on_cancel_or_error(tmp_path, snow_config, monkeypatch, cancel):
    from dataclasses import replace

    from snow_agent.core.agent_buddies import default_buddy

    config, _ = _write_models_yaml(tmp_path)
    ws = tmp_path / "ws"
    ws.mkdir()
    command = shell_command(
        "echo $$ > running; exec sleep 30",
        "Set-Content -Encoding ascii running $PID; sleep 30",
    )
    adapter = _ScriptedAdapter([
        _tool_call("bash", "Bash", {"command": command, "timeout": 1}),
        _reply("waiting") if cancel else SnowError("model_request_failed", "failed"),
    ])
    adapters = iter((_ScriptedAdapter([]), adapter))
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_a, **_kw: next(adapters))

    async def scenario():
        runtime = AgentRuntime.open(RuntimeSpec(
            capabilities=INTERACTIVE_CAPABILITIES, config_path=config,
            cwd=ws, use_persistence=False,
        ))
        try:
            helper = replace(default_buddy(), tools=("Bash",))
            task = runtime.ask_buddy(helper, "run", lambda _: None)
            await _wait_idle(runtime, lambda: len(adapter.requests) == 2)
            if cancel:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                result = await task
                assert not result.ok and result.error.code == "model_request_failed"
            pid = int((ws / "running").read_text())
            with pytest.raises(ProcessLookupError):
                probe_pid(pid)
        finally:
            await runtime.close()

    asyncio.run(scenario())
