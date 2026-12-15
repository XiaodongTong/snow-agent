"""Exercise scheduling through real AgentSession turns, without timing races."""

import asyncio
import threading
from pathlib import Path

import pytest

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
from snow_agent.core.agent_tool_batch import MAX_PARALLEL_TOOLS
from snow_agent.core.model_messages import ToolCall
from snow_agent.core.web_http import WebResponse
from test_agent_history import Script, payload, read, root, search
from test_agent_loop import _collect


def file_call(key, path):
    return ToolCall(key, "Read", {"file_path": path})


def test_bounded_overlap_refills_free_slot_and_pairs_before_delivery(tmp_path, monkeypatch):
    assert MAX_PARALLEL_TOOLS == 4
    calls = [file_call(str(i), str(i)) for i in range(5)]
    script = Script(calls, "done")
    session = root(tmp_path, script)
    entered = threading.Barrier(4, timeout=5)
    release = threading.Event()
    now = 0
    monkeypatch.setattr(agent_request_metrics, "monotonic_ns", lambda: now * 1_000_000)

    def execute(name, args):
        key = args["file_path"]
        if key != "4":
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
        async for event in session.run_turn("task", "key"):
            events.append(event)
            if isinstance(event, ToolCallFinished):
                if event.call_id == "3":
                    now = 100
                    session.inbox.enqueue("addendum", "steer")
                    session.background.finish_subagent(
                        "bg", "explore", "completed", {"text": "bg-done"}, deliver=True
                    )
                elif event.call_id == "4":
                    now = 300
                    release.set()
        return events

    events = asyncio.run(drive())
    live = [e for e in events if isinstance(e, (ToolCallStarted, ToolCallFinished))]
    assert [e.call_id for e in live if isinstance(e, ToolCallStarted)] == list("01234")
    assert [type(e) for e in live[:6]] == [ToolCallStarted] * 4 + [
        ToolCallFinished,
        ToolCallStarted,
    ]
    done = [e for e in live if isinstance(e, ToolCallFinished)]
    assert [e.call_id for e in done[:2]] == ["3", "4"]
    assert [e.duration_ms for e in done] == [0, 0, 300, 300, 300]
    assert events.index(done[-1]) < next(
        i for i, e in enumerate(events) if isinstance(e, SteerInjected)
    )
    assert events.index(done[-1]) < next(
        i for i, e in enumerate(events) if isinstance(e, BackgroundNotificationDelivered)
    )
    assert isinstance(events[-1], TurnFinished)
    messages = script.requests[1][0]
    assert [m["tool_call_id"] for m in messages[2:7]] == list("01234")
    assert [payload(messages, i)["data"]["path"] for i in (2, 5, 6)] == ["0", "3", "4"]
    assert payload(messages, 3)["error"]["code"] == "tool_execution_failed"
    assert "private text" not in str(messages)
    assert payload(messages, 4)["error"]["code"] == "not_found"
    assistant = session.conversation_history[1]
    assert assistant.progress.batch == 1
    metrics = assistant.request_metrics
    assert (metrics.tool_batch_ms, metrics.tool_call_count, metrics.tool_error_count) == (300, 5, 2)


def test_real_reads_edit_reads_bash_and_serial_boundaries(tmp_path, monkeypatch):
    for name in "abcd":
        (tmp_path / name).write_text("old")
    calls = [
        file_call("1", "a"),
        file_call("2", "b"),
        ToolCall("3", "Grep", {"pattern": "old", "path": "c"}),
        ToolCall("4", "Edit", {"file_path": "a", "old_string": "old", "new_string": "new"}),
        file_call("5", "a"),
        file_call("6", "d"),
        ToolCall("7", "Bash", {"command": "cat a > d"}),
        file_call("8", "d"),
        ToolCall("9", "Write", {"file_path": "a", "content": "last"}),
        file_call("10", "a"),
        ToolCall("11", "Unknown", {}),
        file_call("12", "b"),
        ToolCall("13", "AskUserQuestion", {}),
        file_call("14", "a"),
        ToolCall("15", "Subagent", {}),
        file_call("16", "c"),
    ]
    script = Script(calls, "done")
    session = root(tmp_path, script)
    execute = session._tools.execute
    before, after = threading.Barrier(3, timeout=5), threading.Barrier(2, timeout=5)

    def synchronized(name, args):
        if name in ("Read", "Grep"):
            if (tmp_path / "a").read_text() == "old":
                before.wait()
            elif (tmp_path / "d").read_text() != "new":
                after.wait()
        return execute(name, args)

    monkeypatch.setattr(session._tools, "execute", synchronized)
    events = _collect(session)
    active = set()
    results = {}
    for event in events:
        if isinstance(event, ToolCallStarted):
            active.add(event.call_id)
            if event.name not in ("Read", "Grep"):
                assert active == {event.call_id}
        elif isinstance(event, ToolCallFinished):
            if event.name not in ("Read", "Grep"):
                assert active == {event.call_id}
            active.remove(event.call_id)
            results[event.call_id] = event
    assert not active and isinstance(events[-1], TurnFinished)
    assert [key for key, e in results.items() if not e.ok] == ["11", "13", "15"]
    assert [key for key, e in results.items() if e.display] == ["4", "9"]
    assert [results[k].result["data"]["lines"][0]["text"] for k in ("1", "5", "6", "8", "10")] == [
        "old",
        "new",
        "old",
        "new",
        "last",
    ]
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
    overlap = threading.Barrier(4, timeout=5)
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
        if url.endswith("/a"):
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
def test_stop_joins_workers_discards_queue_and_reuses_session(tmp_path, monkeypatch, stop):
    calls = [file_call(str(i), str(i)) for i in range(8)]
    calls.append(ToolCall("write", "Write", {"file_path": "late", "content": "late"}))
    session = root(tmp_path, Script(calls, [file_call("fresh", "fresh")], "done"))
    started, exited = [], []
    ready, release = threading.Event(), threading.Event()
    original = session._tools.execute

    def execute(name, args):
        key = args["file_path"]
        if key == "fresh":
            return original(name, args)
        started.append(key)
        if len(started) == 4:
            ready.set()
        if stop != "close" or key != "3":
            assert release.wait(5)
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
        assert sorted(started) == sorted(exited) == list("0123")
        assert not session.conversation_history
        (tmp_path / "fresh").write_text("fresh")
        followup = [e async for e in session.run_turn("again", "key")]
        assert isinstance(followup[-1], TurnFinished)
        assert next(e for e in followup if isinstance(e, ToolCallFinished)).ok

    asyncio.run(scenario())
