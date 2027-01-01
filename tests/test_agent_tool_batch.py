"""Exercise parallel tool batch scheduling through real AgentSession turns."""

import asyncio
import threading
import time
from pathlib import Path

import pytest

from _platform_checks import shell_command
from snow_agent.core import agent_request_metrics, agent_web_tools, web_fetch
from snow_agent.core.agent_events import (
    BackgroundNotificationDelivered,
    SteerInjected,
    ToolCallFinished,
    ToolCallStarted,
    TurnCancelled,
    TurnFinished,
)
from snow_agent.core.agent_history import HistoryView
from snow_agent.core.model_messages import ToolCall
from snow_agent.core.web_http import WebResponse
from test_agent_history import Script, payload, read, root, search
from test_agent_loop import _collect


def file_call(key, path):
    return ToolCall(key, "Read", {"file_path": path})


def test_unbounded_overlap_and_in_order_pairing_before_delivery(tmp_path, monkeypatch):
    """All non-conflicting calls start concurrently with no cap and pair in order."""
    calls = [file_call(str(i), str(i)) for i in range(6)]
    script = Script(calls, "done")
    session = root(tmp_path, script)
    entered = threading.Barrier(6, timeout=5)
    release = threading.Event()
    now = 0
    monkeypatch.setattr(agent_request_metrics, "monotonic_ns", lambda: now * 1_000_000)

    def execute(name, args):
        key = args["file_path"]
        entered.wait()
        if key in ("0", "1", "2"):
            assert release.wait(5)
        if key == "1":
            raise RuntimeError("private text")
        if key == "2":
            return {"ok": False, "error": {"code": "not_found", "message": "missing"}}
        return {"ok": True, "data": {"path": key, "lines": []}}

    monkeypatch.setattr(session._tools, "execute", execute)

    async def drive():
        nonlocal now
        events = []
        fast_done = 0
        async for event in session.run_turn("task", "key"):
            events.append(event)
            if isinstance(event, ToolCallFinished) and event.call_id in ("3", "4", "5"):
                fast_done += 1
                if fast_done == 1:
                    now = 100
                    session.inbox.enqueue("addendum", "steer")
                    session.background.finish_subagent(
                        "bg", "explore", "completed", {"text": "bg-done"}, deliver=True
                    )
                elif fast_done == 3:
                    now = 300
                    release.set()
        return events

    events = asyncio.run(drive())
    live = [e for e in events if isinstance(e, (ToolCallStarted, ToolCallFinished))]
    assert [e.call_id for e in live if isinstance(e, ToolCallStarted)] == list("012345")
    # All 6 started before any completed.
    assert [type(e) for e in live[:6]] == [ToolCallStarted] * 6
    done = [e for e in live if isinstance(e, ToolCallFinished)]
    assert sorted(e.call_id for e in done[:3]) == ["3", "4", "5"]
    assert sorted(e.call_id for e in done[3:]) == ["0", "1", "2"]
    assert events.index(done[-1]) < next(
        i for i, e in enumerate(events) if isinstance(e, SteerInjected)
    )
    assert events.index(done[-1]) < next(
        i for i, e in enumerate(events) if isinstance(e, BackgroundNotificationDelivered)
    )
    assert isinstance(events[-1], TurnFinished)
    messages = script.requests[1][0]
    assert [m["tool_call_id"] for m in messages[2:8]] == list("012345")
    assert [payload(messages, i)["data"]["path"] for i in (2, 5, 6, 7)] == ["0", "3", "4", "5"]
    assert payload(messages, 3)["error"]["code"] == "tool_execution_failed"
    assert "private text" not in str(messages)
    assert payload(messages, 4)["error"]["code"] == "not_found"
    assistant = session.conversation_history[1]
    assert assistant.progress.batch == 1
    metrics = assistant.request_metrics
    assert (metrics.tool_batch_ms, metrics.tool_call_count, metrics.tool_error_count) == (300, 6, 2)


def test_parallel_different_files_and_per_file_rw_locking(tmp_path, monkeypatch):
    """Edits/Writes to different files run in parallel; same-file ops serialize in order."""
    (tmp_path / "a").write_text("v0", encoding="utf-8")
    (tmp_path / "b").write_text("old-b", encoding="utf-8")
    (tmp_path / "c").write_text("old-c", encoding="utf-8")
    calls = [
        file_call("r1", "a"),
        file_call("r2", "./a"),
        ToolCall("e1", "Edit", {"file_path": "a", "old_string": "v0", "new_string": "v1"}),
        ToolCall(
            "e2",
            "Edit",
            {"path": str(tmp_path / "a"), "old_string": "v1", "new_string": "v2"},
        ),
        file_call("r3", "a"),
        ToolCall("eb", "Edit", {"file_path": "b", "old_string": "old-b", "new_string": "new-b"}),
        ToolCall("wc", "Write", {"file_path": "c", "content": "new-c"}),
        ToolCall("wd", "Write", {"file_path": "d", "content": "new-d"}),
    ]
    script = Script(calls, "done")
    session = root(tmp_path, script)
    execute = session._tools.execute
    # r1, r2, eb, wc, wd have no conflict with each other and must overlap simultaneously.
    wave = threading.Barrier(5, timeout=5)
    lock = threading.Lock()
    active_a: list[str] = []

    def traced(name, args):
        raw_path = args.get("file_path") or args.get("path")
        is_a = raw_path is not None and Path(
            raw_path if Path(raw_path).is_absolute() else tmp_path / raw_path
        ).resolve() == (tmp_path / "a").resolve()
        if is_a:
            with lock:
                if name in ("Edit", "Write"):
                    assert not active_a, f"concurrent access on 'a' during {name}: {active_a}"
                else:
                    assert all(kind == "Read" for kind in active_a)
                active_a.append(name)
        try:
            if name == "Read" and is_a and (tmp_path / "a").read_text() == "v0":
                wave.wait()
            elif not is_a and name in ("Edit", "Write"):
                wave.wait()
            return execute(name, args)
        finally:
            if is_a:
                with lock:
                    active_a.remove(name)

    monkeypatch.setattr(session._tools, "execute", traced)
    events = _collect(session)
    assert isinstance(events[-1], TurnFinished)
    results = {e.call_id: e for e in events if isinstance(e, ToolCallFinished)}
    assert all(e.ok for e in results.values())
    assert [results[k].result["data"]["lines"][0]["text"] for k in ("r1", "r2", "r3")] == [
        "v0",
        "v0",
        "v2",
    ]
    assert (tmp_path / "a").read_text() == "v2"
    assert (tmp_path / "b").read_text() == "new-b"
    assert (tmp_path / "c").read_text() == "new-c"
    assert (tmp_path / "d").read_text() == "new-d"
    assert [m["tool_call_id"] for m in script.requests[1][0][2:]] == [c.call_id for c in calls]


def test_parallel_bash_commands_run_concurrently_and_handoff_together(tmp_path):
    """Multiple Bash calls in one response execute concurrently instead of waiting serially."""
    # Mutual rendezvous: cmd1 creates m1 and waits for m2; cmd2 creates m2 and waits for m1.
    # This can only succeed when both Bash calls execute at the same time.
    cmd1 = shell_command(
        "touch m1; while [ ! -f m2 ]; do sleep 0.02; done; echo first > out1.txt; echo from-1",
        "New-Item -ItemType File m1 -Force | Out-Null; "
        "while (!(Test-Path m2)) { Start-Sleep -Milliseconds 20 }; "
        "Set-Content -Encoding ascii out1.txt first; echo from-1",
    )
    cmd2 = shell_command(
        "touch m2; while [ ! -f m1 ]; do sleep 0.02; done; echo second > out2.txt; echo from-2",
        "New-Item -ItemType File m2 -Force | Out-Null; "
        "while (!(Test-Path m1)) { Start-Sleep -Milliseconds 20 }; "
        "Set-Content -Encoding ascii out2.txt second; echo from-2",
    )
    calls = [
        ToolCall("b1", "Bash", {"command": cmd1, "timeout": 5}),
        ToolCall("b2", "Bash", {"command": cmd2, "timeout": 5}),
    ]
    script = Script(calls, "both ran")
    session = root(tmp_path, script)
    try:
        events = _collect(session)
        assert isinstance(events[-1], TurnFinished)
        results = {e.call_id: e for e in events if isinstance(e, ToolCallFinished)}
        assert results["b1"].ok and "from-1" in results["b1"].result["data"]["stdout"]
        assert results["b2"].ok and "from-2" in results["b2"].result["data"]["stdout"]
        # Both Bash write receipts were observed without clobbering each other.
        assert {f.path for f in events[-1].files} >= {"out1.txt", "out2.txt"}
    finally:
        session.terminate_all_background(reset=True)

    # Issue #48 scenario: two slow Bash commands with timeout=1 start together and
    # both hand off around t=1s rather than waiting serially (~2s).
    slow1 = shell_command(
        "echo s1; sleep 2.2; echo s1-done > bg1.txt",
        "echo s1; Start-Sleep -Milliseconds 2200; Set-Content -Encoding ascii bg1.txt s1-done",
    )
    slow2 = shell_command(
        "echo s2; sleep 2.2; echo s2-done > bg2.txt",
        "echo s2; Start-Sleep -Milliseconds 2200; Set-Content -Encoding ascii bg2.txt s2-done",
    )
    bg_calls = [
        ToolCall("s1", "Bash", {"command": slow1, "timeout": 1}),
        ToolCall("s2", "Bash", {"command": slow2, "timeout": 1}),
    ]
    bg_session = root(tmp_path, Script(bg_calls, "handed off"))
    try:
        started = time.monotonic()
        events = _collect(bg_session)
        elapsed = time.monotonic() - started
        assert isinstance(events[-1], TurnFinished)
        finished = {e.call_id: e for e in events if isinstance(e, ToolCallFinished)}
        assert finished["s1"].result["data"]["backgrounded"] is True
        assert finished["s2"].result["data"]["backgrounded"] is True
        # Parallel 1s handoff completes well before 2s serial handoff.
        assert elapsed < 1.9
        assert bg_session.background.running_count == 2
        # Wait for both background commands to complete and flush their distinct traces.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and bg_session.background.running_count > 0:
            time.sleep(0.05)
        assert bg_session.background.running_count == 0
        assert len(bg_session.background.pending_deliveries()) == 2
        assert (tmp_path / "bg1.txt").exists() and (tmp_path / "bg2.txt").exists()
    finally:
        bg_session.terminate_all_background(reset=True)


def test_exclusive_tools_remain_serial_barriers(tmp_path, monkeypatch):
    """Interactive prompts, EnterWorktree, and TaskStop run exclusively in call order."""
    for name in "abcd":
        (tmp_path / name).write_text("old", encoding="utf-8")
    calls = [
        file_call("1", "a"),
        file_call("2", "b"),
        ToolCall("3", "AskUserQuestion", {}),
        file_call("4", "c"),
        ToolCall("5", "SubmitPlan", {}),
        file_call("6", "d"),
        ToolCall("7", "TaskStop", {}),
        ToolCall("8", "Unknown", {}),
        file_call("9", "a"),
    ]
    script = Script(calls, "done")
    session = root(tmp_path, script)
    execute = session._tools.execute
    before = threading.Barrier(2, timeout=5)

    def synchronized(name, args):
        if name == "Read" and args["file_path"] in ("a", "b"):
            # Calls 1 and 2 overlap before the AskUserQuestion barrier.
            if not getattr(synchronized, "done_first_wave", False):
                before.wait()
                synchronized.done_first_wave = True
        return execute(name, args)

    monkeypatch.setattr(session._tools, "execute", synchronized)
    events = _collect(session)
    active = set()
    results = {}
    exclusive = {"AskUserQuestion", "SubmitPlan", "TaskStop"}
    for event in events:
        if isinstance(event, ToolCallStarted):
            active.add(event.call_id)
            if event.name in exclusive:
                assert active == {event.call_id}
        elif isinstance(event, ToolCallFinished):
            if event.name in exclusive:
                assert active == {event.call_id}
            active.remove(event.call_id)
            results[event.call_id] = event
    assert not active and isinstance(events[-1], TurnFinished)
    assert [key for key, e in results.items() if not e.ok] == ["3", "5", "7", "8"]
    assert [m["tool_call_id"] for m in script.requests[1][0][2:]] == [c.call_id for c in calls]


def test_history_snapshot_and_concurrent_web_pages(tmp_path, monkeypatch):
    calls = [
        search("task"),
        read(0),
        ToolCall("s", "WebSearch", {"query": "task"}),
        ToolCall("a", "WebFetch", {"url": "https://example.test/a"}),
        ToolCall("b", "WebFetch", {"url": "https://example.test/b"}),
    ]
    script = Script(calls, "done")
    session = root(tmp_path, script)
    overlap = threading.Barrier(5, timeout=5)
    pages = threading.Barrier(2, timeout=5)
    original = HistoryView.execute
    snapshots = []

    def lookup(view, name, args):
        snapshots.append(view)
        overlap.wait()
        return original(view, name, args)

    def provider(query, limit, *, scope):
        overlap.wait()
        return {"ok": True, "data": {"query": query, "results": []}}

    def fetch(url, **kwargs):
        overlap.wait()
        pages.wait()
        body = (url[-1] + "\n").encode() * 30000
        return WebResponse(200, {}, body, False, "text/plain", "utf-8")

    monkeypatch.setattr(HistoryView, "execute", lookup)
    monkeypatch.setattr(agent_web_tools, "run_search", provider)
    monkeypatch.setattr(web_fetch, "fetch", fetch)
    events = _collect(session)
    assert isinstance(events[-1], TurnFinished)
    assert snapshots[0] is snapshots[1] and len(snapshots[0].messages) == 1
    messages = script.requests[1][0]
    assert all(payload(messages, i)["ok"] for i in range(2, 7))
    files = [Path(payload(messages, i)["data"]["saved_path"]) for i in (5, 6)]
    assert files[0] != files[1]
    assert [p.read_text() for p in files] == ["a\n" * 30000, "b\n" * 30000]
    assert not list(files[0].parent.glob("*.part"))


@pytest.mark.parametrize("stop", ["session", "task", "close"])
def test_stop_joins_workers_discards_blocked_and_reuses_session(tmp_path, monkeypatch, stop):
    calls = [file_call(str(i), str(i)) for i in range(6)]
    # Blocked by file lock on "0" and by exclusive barrier, so neither may start.
    calls.append(ToolCall("write-0", "Write", {"file_path": "0", "content": "late"}))
    calls.append(ToolCall("ask", "AskUserQuestion", {}))
    calls.append(ToolCall("after-ask", "Write", {"file_path": "late", "content": "late"}))
    session = root(tmp_path, Script(calls, [file_call("fresh", "fresh")], "done"))
    started, exited = [], []
    lock = threading.Lock()
    ready, release = threading.Event(), threading.Event()
    original = session._tools.execute

    def execute(name, args):
        key = args.get("file_path", name)
        if key == "fresh":
            return original(name, args)
        with lock:
            started.append(key)
            if len(started) == 6:
                ready.set()
        if stop != "close" or key != "5":
            assert release.wait(5)
        with lock:
            exited.append(key)
        return {"ok": True, "data": {"path": key, "lines": []}}

    monkeypatch.setattr(session._tools, "execute", execute)
    monkeypatch.setattr(session._tools, "interrupt", release.set)

    async def scenario():
        gen = session.run_turn("discard", "key")
        events = []

        async def drive():
            async for event in gen:
                events.append(event)
                if stop == "close" and isinstance(event, ToolCallFinished):
                    return

        task = asyncio.create_task(drive())
        assert await asyncio.to_thread(ready.wait, 3)
        if stop == "session":
            session.cancel()
        elif stop == "task":
            task.cancel()
        await asyncio.wait_for(task, 3)
        if stop == "close":
            await gen.aclose()
        else:
            assert isinstance(events[-1], TurnCancelled)
            assert not any(isinstance(e, ToolCallFinished) for e in events)
        assert sorted(started) == sorted(exited) == list("012345")
        assert not session.conversation_history
        (tmp_path / "fresh").write_text("fresh")
        followup = [e async for e in session.run_turn("again", "key")]
        assert isinstance(followup[-1], TurnFinished)
        assert next(e for e in followup if isinstance(e, ToolCallFinished)).ok

    asyncio.run(scenario())
