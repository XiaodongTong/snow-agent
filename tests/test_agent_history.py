"""Root-session evidence, with real turns, checkpoint folds and protocol requests."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from dataclasses import replace

import pytest

from snow_agent.core import agent_loop
from snow_agent.core.agent_capability_tools import AgentTools
from snow_agent.core.agent_context import cut_points, message_tokens, prepare_request
from snow_agent.core.agent_events import ToolCallFinished, TurnCancelled, TurnFailed, TurnFinished
from snow_agent.core.agent_evidence import EvidencePolicy
from snow_agent.core.agent_goal import GoalCriteria
from snow_agent.core.agent_goal_verify import ReadOnlyAgentTools
from snow_agent.core.agent_history import PAGE_BYTES, HistoryView
from snow_agent.core.agent_loop import AgentSession, LoopLimits
from snow_agent.core.agent_plan import PLAN
from snow_agent.core.agent_session_store import SessionStore
from snow_agent.core.agent_summary import Checkpoint
from snow_agent.core.agent_tool_results import result_json, serialized_bytes
from snow_agent.core.agent_tools import WorkspaceTools
from snow_agent.core.agent_usage import MESSAGE_OVERHEAD_TOKENS, estimate_text_tokens
from snow_agent.core.errors import SnowError
from snow_agent.core.logutil import get_logger
from snow_agent.core.model_adapter import (
    AnthropicModelAdapter,
    OpenAIModelAdapter,
    OpenAIResponsesModelAdapter,
)
from snow_agent.core.model_limits import LimitSignal
from snow_agent.core.model_messages import (
    AssistantDone,
    NeutralMessage,
    OpaqueReasoningPart,
    RedactedThinkingPart,
    StreamDone,
    TextDelta,
    TextPart,
    ThinkingPart,
    TokenUsage,
    ToolCall,
    ToolCallPart,
    ToolResultPart,
    neutral_user_message,
)
from snow_agent.core.model_transport import ModelLimitError
from test_agent_compaction import (
    SID,
    SUMMARY_USAGE,
    UNKNOWN,
    WORK_USAGE,
    answer,
    collect,
    controller,
    manual,
    response_bytes,
    statuses,
    summary,
)
from test_agent_context import _run
from test_agent_goal import _ACHIEVED, _drive, make_machine
from test_model_openai_responses import _call, _completed
from test_model_stream_transport import _chat_chunk, _loopback, _QuietHandler, _sse

SEARCH, READ = "HistorySearch", "HistoryRead"


def search(query, **kwargs):
    return ToolCall("find", SEARCH, {"query": query, **kwargs})


def read(index, **kwargs):
    return ToolCall("get", READ, {"message_index": index, **kwargs})


def call_part(call):
    return ToolCallPart(call.call_id, call.name, call.arguments, json.dumps(call.arguments))


def batch(*calls, text=""):
    parts = (TextPart(text),) if text else ()
    return NeutralMessage("assistant", (*parts, *map(call_part, calls)))


def result(call, text):
    return NeutralMessage("tool", (ToolResultPart(call.call_id, call.name, text),))


def payload(messages, index=-1):
    return json.loads(messages[index]["content"])


class Script:
    def __init__(self, *steps, cite="", high=0, batch_text=""):
        self.steps = iter(steps)
        self.requests = []
        self.folds = []
        self.cite = cite
        self.high = high
        self.batch_text = batch_text

    async def stream(self, messages, tools, key, *, thinking=None):
        usage = WORK_USAGE
        if not tools:
            data = json.loads(messages[1]["content"])
            self.folds.append(data)
            assert "[msg:N]" in messages[0]["content"]
            marker = self.cite(data) if callable(self.cite) else self.cite
            previous = data["previous"]
            if previous and callable(self.cite):
                step = summary(data["through"], "记录方案 A " + marker)
            elif previous:
                step = json.dumps({
                    "base": previous["through"], "through": data["through"], "changes": {},
                    "unchanged_evidence": [data["records"][0][0]] if data["records"] else [],
                })
            else:
                step = summary(data["through"], "记录方案 A " + marker)
            usage = SUMMARY_USAGE
        else:
            self.requests.append((messages, tools))
            step = next(self.steps)
            if callable(step):
                step = step(messages)
            if len(self.requests) <= self.high:
                usage = TokenUsage(80000, 10, 80010, provider_reported=True)
        if isinstance(step, Exception):
            raise step
        if isinstance(step, str):
            yield TextDelta(step)
            yield AssistantDone(answer(step))
        else:
            for call in step:
                yield call
            detail = self.batch_text if len(self.requests) <= self.high else ""
            yield AssistantDone(batch(*step, text=detail))
        yield StreamDone(usage=usage)


def root(path, script, initial=(), **kwargs):
    tools = AgentTools(path, config_dir=path / "config")
    session = AgentSession(UNKNOWN, tools, initial_history=initial, **kwargs)
    session._adapter = script
    return session


@pytest.mark.parametrize("cited", [True, False])
def test_three_automatic_folds_in_one_uncommitted_turn_and_restart(tmp_path, monkeypatch, cited):
    proof = "E_UNIQUE_47"
    (tmp_path / "log").write_text("validation failure\n" + "x" * 330 + proof)
    (tmp_path / "long").write_text("y" * 300)
    run = ToolCall("same", "Bash", {"command": "cat log; echo ran >> count; exit 9"})
    filler = ToolCall("same", "Read", {"file_path": "long"})

    def locate(messages):
        (tmp_path / "log").unlink()
        return [search("validation failure")]

    def verify(messages):
        return [read(payload(messages)["data"]["hits"][0]["message_index"])]

    def respond(messages):
        return payload(messages)["data"]["text"].splitlines()[-2][-len(proof) :]

    script = Script(
        [run],
        [filler],
        [filler],
        [filler],
        locate,
        verify,
        respond,
        cite="[msg:2] [msg:99999] [msg:-1]" if cited else "",
        high=4,
        batch_text="独立工作步骤保留完整的助手正文。" * 100,
    )
    session = root(tmp_path, script, primer="private primer")
    session.switch_model(replace(UNKNOWN, context_window=100000))
    session._adapter = script
    events = _run(session, "start")
    assert isinstance(events[-1], TurnFinished) and events[-1].reply == proof
    assert statuses(events).count("completed") == len(script.folds) == 3
    assert len(script.requests) == 7
    assert proof in str(script.folds[0]) and proof not in str(script.folds[1:])
    assert proof not in str(script.requests[4:6])
    assert proof in str(script.requests[6])
    assert "HistorySearch" in script.requests[4][0][1]["content"]
    assert "private primer" not in str(script.folds)
    assert ("[msg:2]" in session.checkpoint.text) == cited
    assert (
        "[msg:99999]" not in session.checkpoint.text and "[msg:-1]" not in session.checkpoint.text
    )
    assert session.usage_snapshot.session_requests == 10
    assert session.usage_snapshot.summary_usage.total_tokens == 3 * 120
    original = session.conversation_history
    assert cut_points(original) and len(original) == 14 and proof in original[2]["content"]
    assert "Snow history summary" not in str(original)
    store = SessionStore(tmp_path / "db")
    c = controller(tmp_path, store)
    try:
        c.commit_finished_turn(session, user_text="start", reply=proof)
    finally:
        c.close()
    loaded = SessionStore(store.base_dir).load_session(SID)
    assert loaded.messages == original and loaded.checkpoint == session.checkpoint
    again = Script([read(2)] if cited else [search("validation failure")], "done")
    resumed = root(tmp_path, again, loaded.messages, primer="a different primer")
    resumed.checkpoint = loaded.checkpoint
    monkeypatch.setattr(agent_loop, "build_adapter", lambda *_: again)
    resumed.switch_model(replace(UNKNOWN, id="other/model"))
    resumed.set_mode(PLAN)
    assert isinstance(_run(resumed, "resume")[-1], TurnFinished)
    data = payload(again.requests[-1][0])["data"]
    if cited:
        assert proof in data["text"] and data["call_index"] == 1
    else:
        assert data["hits"][0]["message_index"] == 2
    assert resumed.conversation_history[: len(original)] == original
    assert (tmp_path / "count").read_text() == "ran\n"


def test_batch_cutoff_steer_background_and_no_recursive_recall(tmp_path, monkeypatch, capsys):
    (tmp_path / "fact").write_text("fact-117")
    monkeypatch.setattr(get_logger(), "level", logging.INFO)
    script = Script(
        [ToolCall("same", "Read", {"path": "fact"}), search("fact-117"), read(2)],
        [search("fact-117"), read(3), ToolCall("same", READ, {"index": "4"})],
        [search("fact-117"), read(1)],
        "ok",
    )
    session = root(tmp_path, script, primer="fact-117")
    session.set_mode(PLAN)

    async def run():
        async for event in session.run_turn("begin", "secret-credential"):
            if isinstance(event, ToolCallFinished) and event.name == "Read":
                session.inbox.enqueue("fact-117 steer", "steer")
                session.inbox.enqueue("fact-117 queued")
                session.background.finish_subagent(
                    "bg", "explore", "completed", {"text": "fact-117 background"}, deliver=True
                )
        return event

    assert isinstance(asyncio.run(run()), TurnFinished)
    first, second, third, fourth = [r[0] for r in script.requests]
    assert [m.role for m in first] == ["system", "user", "user"]
    assert [m["content"] for m in first[1:]] == ["fact-117", "begin"]
    assert payload(second, -4)["data"]["hits"] == []
    assert payload(second, -3)["error"]["code"] == "history_unavailable"
    assert payload(third, -2)["error"] == payload(third)["error"] == payload(second, -3)["error"]
    assert "note" in payload(third)
    for page in (payload(third, -3), payload(fourth, -2)):
        assert [hit["message_index"] for hit in page["data"]["hits"]] == [6, 5, 2]
    assert payload(fourth)["data"]["text"] == "Read"
    assert len(session.inbox.pending_queues) == 1
    assert "fact-117" not in capsys.readouterr().err


def test_pending_pause_restores_exact_batch_once(tmp_path):
    store = SessionStore(tmp_path / "db")
    (tmp_path / "report").write_text("before-pause")
    script = Script(
        [ToolCall("id", "Read", {"file_path": "report"})],
        ModelLimitError(LimitSignal("budget"), UNKNOWN, 429),
    )
    session = root(tmp_path, script)
    c = controller(tmp_path, store)
    try:
        events = asyncio.run(collect(c.run_turn(session, "inspect", "key")))
        assert isinstance(events[-1], TurnFailed) and not session.conversation_history
    finally:
        c.close()
    loaded = store.load_session(SID)
    assert len(loaded.pending.messages) == 3 and not loaded.messages
    (tmp_path / "report").unlink()
    resumed = root(tmp_path, Script([read(2)], "ok"))
    c = controller(tmp_path, store, loaded=loaded)
    try:
        events = asyncio.run(collect(c.run_turn(resumed, "inspect", "key", resume=True)))
        assert isinstance(events[-1], TurnFinished)
        assert "before-pause" in payload(resumed.adapter.requests[1][0])["data"]["text"]
        assert resumed.conversation_history[:3] == loaded.pending.messages
        assert len(resumed.conversation_history) == 6
        c.commit_finished_turn(resumed, user_text="inspect", reply="ok")
        assert store.load_session(SID).pending is None
    finally:
        c.close()


def test_unfinished_turn_visibility_for_history_recall(tmp_path):
    store = SessionStore(tmp_path / "db")
    (tmp_path / "note.txt").write_text("unfinished-only-fact")
    c = controller(tmp_path, store)
    try:
        committed_session = root(tmp_path, Script("committed-reply"))
        assert isinstance(
            asyncio.run(collect(c.run_turn(committed_session, "committed-q", "key")))[-1],
            TurnFinished,
        )
        c.commit_finished_turn(committed_session, user_text="committed-q", reply="committed-reply")
        failed_session = root(
            tmp_path,
            Script(
                [ToolCall("r1", "Read", {"file_path": "note.txt"})],
                SnowError("model_request_failed", "interrupted"),
            ),
            committed_session.conversation_history,
        )
        assert isinstance(
            asyncio.run(collect(c.run_turn(failed_session, "read note", "key")))[-1],
            TurnFailed,
        )
        assert len(failed_session.conversation_history) == 2
        loaded = store.load_session(SID)
        assert len(loaded.messages) == 2
        assert loaded.unfinished is not None and len(loaded.unfinished.request.messages) == 3

        # Resuming the unfinished turn can recall the restored paired tool output.
        resumed = root(tmp_path, Script([read(4)], "ok"), loaded.messages)
        events = asyncio.run(collect(c.run_turn(resumed, "read note", "key", resume=True)))
        assert isinstance(events[-1], TurnFinished)
        assert "unfinished-only-fact" in payload(resumed.adapter.requests[1][0])["data"]["text"]
    finally:
        c.close()

    # Discarding the unfinished turn keeps it out of committed history recall.
    c2 = controller(tmp_path, store, loaded=store.load_session(SID))
    try:
        assert c2.pending is not None
        c2.save_pending(None)
        assert store.load_session(SID).unfinished is None
        fresh = root(tmp_path, Script([search("unfinished-only-fact")], "ok"), loaded.messages)
        events = asyncio.run(collect(c2.run_turn(fresh, "check recall", "key")))
        assert isinstance(events[-1], TurnFinished)
        assert payload(fresh.adapter.requests[1][0])["data"]["hits"] == []
    finally:
        c2.close()


def test_failure_cancel_and_new_session_drop_hits(tmp_path, monkeypatch):
    script = Script([search("discard")], SnowError("failed", "error"), [search("discard")], "ok")
    session = root(tmp_path, script)
    assert isinstance(_run(session, "discard")[-1], TurnFailed)
    assert not session.conversation_history
    assert isinstance(_run(session, "keep")[-1], TurnFinished)
    assert not payload(script.requests[-1][0])["data"]["hits"]
    original = session.conversation_history
    session._adapter = Script([search("no-matches")], "not reached")
    ready = threading.Event()
    release = threading.Event()
    project = EvidencePolicy.project

    def slow(policy, messages, index):
        ready.set()
        assert release.wait(2)
        return project(policy, messages, index)

    async def cancel():
        task = asyncio.create_task(collect(session.run_turn("discard", "key")))
        try:
            assert await asyncio.to_thread(ready.wait, 2)
            session.cancel()
        finally:
            release.set()
        assert isinstance((await task)[-1], TurnCancelled)

    with monkeypatch.context() as patch:
        patch.setattr(EvidencePolicy, "project", slow)
        asyncio.run(cancel())
    assert session.conversation_history == original
    session._adapter = Script([search("discard")], "ok")
    _run(session, "new")
    assert payload(session.adapter.requests[-1][0])["data"]["hits"] == []
    # Even reusing the host toolset cannot transfer a view into a new session.
    other = AgentSession(UNKNOWN, session._tools, initial_history=(answer("other"),))
    other._adapter = Script([search("keep"), read(0)], "ok")
    _run(other, "start")
    assert payload(other.adapter.requests[-1][0], -2)["data"]["hits"] == []
    assert payload(other.adapter.requests[-1][0])["data"]["text"] == "other"


def view(*messages):
    return HistoryView(messages, EvidencePolicy("active-credential"), lambda: False)


def test_filter_before_match_read_and_fold_including_reused_ids(tmp_path):
    private = ToolCall("same", "Read", {"filePath": "/dir/MODELS.YAML"})
    public = ToolCall("same", "Read", {"file_path": "public"})
    recall = search("never-query")
    grep = ToolCall("grep", "Grep", {"path": "."})
    mixed = batch(public, recall, text="visible")
    hidden = (
        ThinkingPart("never-thought", "never-signature"),
        OpaqueReasoningPart({"never-opaque": True}),
        RedactedThinkingPart("never-redacted"),
    )
    original = (
        NeutralMessage("system", (TextPart("never-primer"),)),
        batch(private),
        result(private, result_json({"ok": False, "error": {"message": "never-config"}})),
        replace(mixed, parts=(*hidden, *mixed.parts)),
        result(public, "past-result\n[Output truncated. Continue reading with offset: 42]"),
        result(recall, "never-copy"),
        batch(grep),
        result(
            grep,
            result_json(
                {
                    "ok": True,
                    "data": {"matches": [{"path": "work/.env.prod", "text": "never-match"}]},
                }
            ),
        ),
        batch(read(5)),
        result(read(5), "never-error"),
        NeutralMessage("assistant", hidden),
        answer(
            "a" * 9000 + "\npassword=never-password\nAuthorization: Bearer never-token\n"
            "https://name:never-auth@site/\nactive-credential\nallowed"
        ),
        answer("latest"),
    )
    history = view(*original)
    unavailable = history.execute(READ, {"message_index": 900})
    assert unavailable["error"]["code"] == "history_unavailable"
    for i in (0, 2, 5, 7, 8, 9, 10):
        assert history.execute(READ, {"message_index": i}) == unavailable
    for term in ("never-", "active-credential", "public", "HistorySearch", "HistoryRead"):
        assert history.execute(SEARCH, {"query": term})["data"]["hits"] == []
    assert history.execute(READ, {"message_index": 3})["data"]["text"] == "visible\nRead"
    assert history.execute(READ, {"message_index": 4})["data"]["text"].endswith("offset: 42]")
    assert history.execute(READ, {"message_index": 4})["data"]["call_index"] == 3
    assert "never-" not in str(history.execute(READ, {"message_index": 11, "offset": 9005}))
    assert history.execute(SEARCH, {"query": "allowed"})["data"]["hits"][0]["message_index"] == 11
    script = Script(cite="[msg:4] [msg:5] [msg:7] [msg:10] [msg:12] [msg:2] [msg:bad]")
    s = root(tmp_path, script, original)
    assert statuses(manual(s))[-1] == "completed"
    assert "never-" not in str(script.folds)
    assert "past-result" in str(script.folds)
    assert s.checkpoint.text.count("[msg:") == 1 and "[msg:4]" in s.checkpoint.text


@pytest.mark.parametrize(
    "expression",
    [
        "string(kv.Key)",
        "map[string]any(m.env)",
        "os.Stat(p.pem)",
        "x.Key)",
        "x.env)",
        "x.pem,",
        "x.Key;",
        "x.Key",
    ],
)
def test_shell_source_keeps_foreground_and_background_evidence(expression):
    command = f"cat > x.go <<'EOF'\n\tv := {expression}\nEOF"
    call = ToolCall("code", "Bash", {"command": command})
    notification = f"[Background Bash Completed: bg]\nCommand: {command}\nStatus: done\nusable"
    policy = EvidencePolicy()
    assert not policy.private_call(call_part(call))
    assert policy.redact_data(notification) == notification
    history = view(batch(call), result(call, "usable"), neutral_user_message(notification))
    hits = history.execute(SEARCH, {"query": "usable"})["data"]["hits"]
    assert [hit["message_index"] for hit in hits] == [2, 1]


@pytest.mark.parametrize(
    "command",
    [
        "cat .env",
        "cat ~/.config/app/config.yaml",
        "ssh --key id_rsa",
        "echo $(cat dev.key)",
        "cat < server.pem",
        "cat dev.env; echo done",
        "tool --cert=client.pem",
    ],
)
def test_private_shell_arguments(command):
    assert EvidencePolicy().private_call(call_part(ToolCall("id", "Bash", {"command": command})))


@pytest.mark.parametrize(
    "path", [".env", "a/b.pem", "search.yaml", "decision_model.yaml", "x.key", "config.json"]
)
def test_private_paths_and_shell_notifications(path):
    call = ToolCall("same", "Bash", {"cmd": f"cat '{path}'"})
    history = view(
        batch(call),
        result(call, "priv-data"),
        neutral_user_message(
            f"[Background Bash Completed: bg]\nCommand: cat {path}\nStatus: done\npriv-data"
        ),
        neutral_user_message(
            "[Background Bash Completed: bg2]\nCommand: echo priv-data\nStatus: done\nusable"
        ),
    )
    assert not history.execute(SEARCH, {"query": "priv-data"})["data"]["hits"]
    assert history.execute(SEARCH, {"query": "usable"})["data"]["hits"][0]["tool_name"] == "Bash"


def test_multiple_segments_may_only_retain_previously_cited_sources(tmp_path):
    initial = tuple(
        m for i in range(4) for m in (neutral_user_message(f"task {i}"), answer("x" * 2600))
    )
    model = Script(cite="[msg:1]")
    session = root(tmp_path, model, initial)
    session.switch_model(replace(UNKNOWN, context_window=1600))
    session._adapter = model
    assert statuses(manual(session))[-1] == "completed"
    assert len(model.folds) >= 2
    assert "[msg:1]" in session.checkpoint.text and "[msg:0]" not in session.checkpoint.text
    forged = Script(cite=lambda data: "[msg:1]" if not data["previous"] else "[msg:1] [msg:0]")
    rejected = root(tmp_path, forged, initial)
    rejected.switch_model(replace(UNKNOWN, context_window=1600))
    rejected._adapter = forged
    assert statuses(manual(rejected))[-1] == "failed"
    assert len(forged.folds) == 2 and rejected.checkpoint is None
    old = Checkpoint(2, summary(2, "old summary [msg:2] [msg:1]"))
    checked = old.checked(initial, EvidencePolicy())
    assert "[msg:2]" not in checked.text and "[msg:1]" in checked.text
    assert "HistoryRead" not in str(checked.prefix(initial, ()))
    assert "HistorySearch" not in str(checked.prefix(initial, ({"name": READ},)))


@pytest.mark.parametrize(
    "name,params",
    [
        (SEARCH, {}),
        (SEARCH, {"query": ""}),
        (SEARCH, {"query": "  "}),
        (SEARCH, {"query": "x" * 257}),
        (SEARCH, {"query": "q", "limit": 21}),
        (SEARCH, {"query": "q", "limit": 0}),
        (SEARCH, {"query": "q", "before": -1}),
        (SEARCH, {"query": "q", "regex": True}),
        (SEARCH, {"query": "q", "sql": "select"}),
        (READ, {"message_index": True}),
        (READ, {"message_index": -1}),
        (READ, {"message_index": 0, "offset": 100}),
        (READ, {"message_index": 0, "offset": -1}),
        (READ, {"message_index": 0, "session_id": "other"}),
        (READ, {"index": 0, "path": None}),
    ],
)
def test_invalid_params(name, params):
    assert view(answer("a")).execute(name, params)["error"]["code"] == "invalid_params"


def test_unicode_paging_casefold_and_bounds():
    text = "ß" * 2000 + '方案 A.*"\n' + '中🙂"\n' * 2000
    history = view(*(answer(text) for _ in range(30)))
    assert history.execute(SEARCH, {"query": ".*", "before": 0})["data"]["hits"] == []
    assert len(history.execute(SEARCH, {"query": "方案"})["data"]["hits"]) == 5
    indices = []
    before = None
    while True:
        page = history.execute(SEARCH, {"query": "方案 a.*", "limit": "20", "before": before})
        assert "note" in page and serialized_bytes(page) <= PAGE_BYTES
        hits = page["data"]["hits"]
        assert 0 < len(hits) < 20 and all("方案 A.*" in hit["excerpt"] for hit in hits)
        indices.extend(hit["message_index"] for hit in hits)
        before = page["data"].get("next_before")
        if before is None:
            break
        assert before == indices[-1]
    assert indices == list(reversed(range(30)))
    output = ""
    while True:
        page = history.execute(READ, {"index": "0", "offset": str(len(output))})
        assert "note" in page and serialized_bytes(page) <= PAGE_BYTES
        data = page["data"]
        assert data["offset"] == len(output)
        output += data["text"]
        if "next_offset" not in data:
            break
        assert data["next_offset"] == len(output)
    assert output == text


def test_worker_only_and_forged_calls(tmp_path):
    worker = root(tmp_path, Script([read(0)], "done"))
    reviewer = AgentSession(UNKNOWN, ReadOnlyAgentTools(tmp_path))
    reviewer._adapter = Script([search("hello"), read(0)], _ACHIEVED)
    machine = make_machine(criteria=GoalCriteria())
    machine.start()
    _drive(machine, worker, tmp_path, reviewer=reviewer)
    assert machine.status == "achieved"
    assert payload(worker.adapter.requests[1][0])["ok"]
    child = AgentSession(UNKNOWN, worker._tools.for_subagent(None), depth=1)
    restricted = AgentSession(UNKNOWN, AgentTools(tmp_path, allowed=frozenset({"Read"})))
    workspace = AgentSession(UNKNOWN, WorkspaceTools(tmp_path))
    for s in (child, restricted, workspace):
        s._adapter = Script([search("hello"), read(0)], "done")
        assert isinstance(_run(s, "hello")[-1], TurnFinished)
    for s in (reviewer, child, restricted, workspace):
        messages, schemas = s.adapter.requests[-1]
        assert not {SEARCH, READ} & {t["name"] for t in schemas}
        assert all(not payload(messages, i)["ok"] for i in (-2, -1))


def frames(protocol, cid, name, args):
    raw = json.dumps(args)
    if protocol == "responses":
        return _sse(_call(cid, name, raw), _completed(None))
    if protocol == "messages":
        from test_agent_usage import _sse as event

        return b"".join(
            event(item)
            for item in [
                {"type": "message_start", "message": {"role": "assistant"}},
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "tool_use", "id": cid, "name": name, "input": {}},
                },
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "input_json_delta", "partial_json": raw},
                },
                {"type": "content_block_stop", "index": 0},
                {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
                {"type": "message_stop"},
            ]
        )
    call = {"index": 0, "id": cid, "type": "function", "function": {"name": name, "arguments": raw}}
    return (
        _sse(_chat_chunk({"tool_calls": [call]}), _chat_chunk({}, "tool_calls"))
        + b"data: [DONE]\n\n"
    )


def wire_payload(request, protocol):
    if protocol == "responses":
        return request["input"][-1]["output"]
    if protocol == "messages":
        return request["messages"][-1]["content"][-1]["content"]
    return request["messages"][-1]["content"]


@pytest.mark.parametrize(
    "adapter,protocol",
    [
        (OpenAIModelAdapter, "chat"),
        (OpenAIResponsesModelAdapter, "responses"),
        (AnthropicModelAdapter, "messages"),
    ],
)
def test_wire_schema_result_cursor_and_budget(tmp_path, monkeypatch, adapter, protocol):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    requests = []
    text = '证据 "🙂\n' * 900

    class Handler(_QuietHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(request)
            if len(requests) == 1:
                body = frames(protocol, "f", "historysearch", {"query": "证据"})
            elif len(requests) == 2:
                body = frames(protocol, "r", "historyread", {"index": "0"})
            elif len(requests) == 3:
                cursor = json.loads(wire_payload(request, protocol))["data"]["next_offset"]
                body = frames(protocol, "more", READ, {"message_index": 0, "offset": cursor})
            else:
                body = response_bytes(protocol, "done")
            self.reply(200, "text/event-stream", body)

    with _loopback(Handler) as url:
        entry = replace(
            UNKNOWN,
            base_url=url + "/v1",
            protocol="anthropic" if protocol == "messages" else "openai",
        )
        s = root(tmp_path, None, (answer(text),), limits=LoopLimits(100))
        s._adapter = adapter(entry)
        events = _run(s, "check")
    assert isinstance(events[-1], TurnFinished) and len(requests) == 4
    schemas = [item.get("function", item) for item in requests[0]["tools"]]
    assert {SEARCH, READ} <= {item["name"] for item in schemas}
    for schema in schemas:
        if schema["name"] in (SEARCH, READ):
            params = schema.get("input_schema", schema.get("parameters"))
            assert params["required"] == (
                ["query"] if schema["name"] == SEARCH else ["message_index"]
            )
    pages = []
    for i, request in enumerate(requests[1:]):
        wire = wire_payload(request, protocol)
        assert len(wire.encode()) <= PAGE_BYTES
        message = s.conversation_history[3 + 2 * i]
        assert wire == message["content"]
        assert message.parts[0].name == (SEARCH if i == 0 else READ)
        assert message_tokens(message) == (
            MESSAGE_OVERHEAD_TOKENS
            + estimate_text_tokens(message["tool_call_id"])
            + estimate_text_tokens(wire)
        )
        pages.append(json.loads(wire)["data"])
    assert pages[0]["hits"][0]["message_index"] == 0
    assert pages[1]["next_offset"] == pages[2]["offset"]
    assert pages[1]["text"] + pages[2]["text"] == text
    budget = prepare_request((), s._schemas(), primer_count=0, context_window=None).budget
    assert (
        budget.tool_tokens
        > prepare_request(
            (), s._tools.schemas(), primer_count=0, context_window=None
        ).budget.tool_tokens
    )
