"""Phase-four regressions for the actual request view and checkpoint decisions."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from dataclasses import replace

import pytest

from snow_agent.core.agent_capability_tools import AgentTools
from snow_agent.core.agent_context import cut_points, prepare_request
from snow_agent.core.agent_events import CompactionProgress, TurnCancelled, TurnFinished
from snow_agent.core.agent_evidence import EvidencePolicy
from snow_agent.core.agent_goal_verify import ReadOnlyAgentTools
from snow_agent.core.agent_history import HistoryView
from snow_agent.core.agent_loop import AgentSession
from snow_agent.core.agent_plan import PLAN
from snow_agent.core.agent_result_compaction import compact_results
from snow_agent.core.agent_session_codec import serialize_message
from snow_agent.core.agent_session_store import SessionStore
from snow_agent.core.agent_summary import FIELDS, Checkpoint, SummaryReport, summarize
from snow_agent.core.agent_usage import SessionUsageTracker
from snow_agent.core.model_adapter import (
    AnthropicModelAdapter,
    OpenAIModelAdapter,
    OpenAIResponsesModelAdapter,
)
from snow_agent.core.model_messages import AssistantDone, StreamDone, ToolCall, neutral_user_message
from snow_agent.core.model_transport import context_overflow
from test_agent_compaction import (
    SUMMARY_USAGE,
    UNKNOWN,
    WORK_USAGE,
    Script,
    answer,
    collect,
    controller,
    manual,
    response_bytes,
    statuses,
)
from test_agent_context import ENTRY, USER, _run
from test_agent_history import batch, result
from test_model_stream_transport import _loopback, _QuietHandler

READ, SEARCH = "HistoryRead", "HistorySearch"
STABLE = "Keep the established schema [msg:0]."


def envelope(call, data=None, *, failure=False):
    payload = (
        {"ok": False, "error": {"code": "not_found", "message": "Intentional failure"}}
        if failure
        else {"ok": True, "data": data}
    )
    return result(call, json.dumps(payload, ensure_ascii=False))


def page(path="notes.txt", start=1, text=None):
    text = text or ("row-data-" * 520)
    return {
        "path": path,
        "start_line": start,
        "lines": [{"line": start, "text": text}],
        "next": start + 1,
        "truncated": True,
    }


def read_page(path="notes.txt", start=1, text=None):
    call = ToolCall("reused", "Read", {"file_path": path, "offset": start})
    return batch(call), envelope(call, page(path, start, text))


@pytest.mark.parametrize("window", [8000, 1_000_000])
@pytest.mark.parametrize(
    "adapter,protocol",
    [
        (OpenAIModelAdapter, "chat"),
        (OpenAIResponsesModelAdapter, "responses"),
        (AnthropicModelAdapter, "messages"),
    ],
)
def test_fixed_work_request_savings_and_actual_wire(
    tmp_path, monkeypatch, adapter, protocol, window
):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    requests = []
    sizes = []
    large = window == 1_000_000

    class Handler(_QuietHandler):
        def do_POST(self):
            sizes.append(int(self.headers["Content-Length"]))
            requests.append(json.loads(self.rfile.read(sizes[-1])))
            self.reply(200, "text/event-stream", response_bytes(protocol, "done"))

    latest = ToolCall("reused", "Read", {"file_path": "latest.txt"})
    bad = ToolCall("second", "Read", {"file_path": "missing.txt"})
    original = (
        USER,
        *read_page() * 4,
        batch(latest, bad),
        envelope(latest, page("latest.txt", text="RECENT_RAW" * 350)),
        envelope(bad, failure=True),
    )
    with _loopback(Handler) as url:
        entry = replace(
            ENTRY,
            base_url=url + "/v1",
            context_window=window,
            protocol="anthropic" if protocol == "messages" else "openai",
        )
        session = AgentSession(entry, AgentTools(tmp_path), initial_history=original)
        session._adapter = adapter(entry)
        raw = prepare_request(
            (*original, neutral_user_message("next steer")),
            session._schemas(),
            primer_count=0,
            context_window=entry.context_window,
        )
        if large:
            # Compare the actual SDK request with a direct send of the full history.
            asyncio.run(collect(session.adapter.stream(raw.messages, raw.tools, "key")))
            baseline = requests.pop()
            assert raw.budget.input_tokens < window // 100
        first = _run(session, "next steer")
        assert isinstance(first[-1], TurnFinished)
        if large:
            assert not statuses(first)
            assert requests[0] == baseline and sizes[0] == sizes[1]
        else:
            assert statuses(first) == ["reduced"]
            reduction = next(e for e in first if isinstance(e, CompactionProgress))
            assert reduction.before == raw.budget.input_tokens
            assert reduction.before >= window * 0.8
            assert reduction.after <= window * 0.6
            assert reduction.reduced_results == 3
            print(f"{protocol}: {reduction.before} -> {reduction.after}, 3 results")
        second = _run(session, "another")
        assert isinstance(second[-1], TurnFinished) and not statuses(second)
    assert len(requests) == 2 and session.usage_snapshot.summary_requests == 0
    # Once under budget the next turn must append to exactly the same tool history.
    key = "input" if protocol == "responses" else "messages"
    prefix = requests[0][key]
    assert requests[1][key][:len(prefix)] == prefix
    for request in requests:
        wire = json.dumps(request, ensure_ascii=False)
        assert wire.count("Snow compacted Read result") == (0 if large else 3)
        assert wire.count("Same result as [msg:8]") == (0 if large else 3)
        assert wire.count("row-data-" * 520) == (4 if large else 1)
        assert "RECENT_RAW" * 350 in wire
        assert "Intentional failure" in wire and "next steer" in wire
        if protocol == "chat":
            calls = [c["id"] for m in request["messages"] for c in m.get("tool_calls", [])]
            results = [m["tool_call_id"] for m in request["messages"] if m["role"] == "tool"]
        elif protocol == "responses":
            calls = [m["call_id"] for m in request["input"] if m.get("type") == "function_call"]
            results = [
                m["call_id"] for m in request["input"] if m.get("type") == "function_call_output"
            ]
        else:
            blocks = [
                block
                for m in request["messages"]
                for block in m["content"]
                if isinstance(block, dict)
            ]
            calls = [b["id"] for b in blocks if b["type"] == "tool_use"]
            tool_results = [b for b in blocks if b["type"] == "tool_result"]
            results = [b["tool_use_id"] for b in tool_results]
            assert [b["tool_use_id"] for b in tool_results if b.get("is_error")] == ["second"]
        assert calls == results == ["reused"] * 5 + ["second"]
    assert session.conversation_history[: len(original)] == original


def test_tool_specific_excerpts_permission_and_recall(tmp_path):
    proof = "UNIQUE_CJK_MIDDLE"
    lines = [f"line {i} " + "普通信息" * 15 for i in range(65)]
    lines[29] = proof
    lines[31] = "AssertionError: wrong result in the middle"
    bash = ToolCall("reused", "Bash", {"command": "check"})
    glob = ToolCall("reused", "Glob", {"pattern": "*.md"})
    grep = ToolCall("reused", "Grep", {"pattern": "hit"})
    web = ToolCall("reused", "WebFetch", {"url": "https://example.invalid"})
    live = ToolCall("reused", "Bash", {"command": "still running"})
    private = read_page("models.yaml", text="hidden proof" * 600)
    changes = (
        USER,
        *read_page(text="甲" * 4000),
        *read_page(text="乙" * 4000),
        *read_page(start=2, text="甲" * 4000),
        *private,
        batch(bash),
        envelope(
            bash,
            {
                "exit_code": -15,
                "timed_out": True,
                "stdout": "\n".join(lines),
                "stderr": "denied",
                "truncated": True,
                "note": "20 original bytes skipped.",
            },
        ),
        batch(glob),
        envelope(
            glob,
            {
                "paths": [f"md/page-{i}.md" for i in range(160)],
                "truncated": True,
            },
        ),
        batch(grep),
        envelope(
            grep,
            {
                "files": [],
                "matches": [{"path": "file", "line": i, "text": "hit" * 100} for i in range(130)],
                "truncated": True,
                "total": 410,
            },
        ),
        batch(web),
        envelope(
            web,
            {
                "url": "https://example.invalid",
                "title": "Article",
                "text": "long " * 1000,
                "saved_path": "web-fetch/record",
                "next": 90,
            },
        ),
        batch(live),
        envelope(live, {"backgrounded": True, "stdout": "wait " * 500}),
        *read_page("latest.txt"),
    )
    original = deepcopy(changes)
    cuts = cut_points(changes)
    policy = EvidencePolicy()
    replacement = compact_results(changes, 0, cuts, policy, True, lambda: False)
    assert replacement == compact_results(changes, 0, cuts, policy, True, lambda: False)
    assert set(replacement) == {2, 6, 10, 12, 14, 16}
    text = {i: message["content"] for i, message in replacement.items()}
    assert "Duplicate" not in str(text) and "lines 2-2" in text[6]
    assert "same Read range returned different content [msg:4]" in text[2]
    assert "offset: 3" in text[6] and "truncated" in text[6]
    assert all(
        token in text[10]
        for token in (
            "AssertionError",
            "exit code: -15",
            "signal 15",
            "timed out",
            "bytes skipped",
            "[stderr]",
            "denied",
        )
    )
    assert proof not in text[10] and "160 paths in this page" in text[12]
    assert "130 matches of 410 total" in text[14] and "file:129:" in text[14]
    assert all(token in text[16] for token in ("Article", "web-fetch/record", "offset: 90"))
    no_recall = compact_results(changes, 0, cuts, policy, False, lambda: False)
    assert "same Read range returned different content [msg:4]" in no_recall[2]["content"]
    assert all("HistoryRead" not in m["content"] for m in no_recall.values())
    assert not compact_results(changes, 0, cuts, policy, True, lambda: True)
    assert changes == original
    assert all(
        serialize_message(changes[i]) == serialize_message(replacement[i]) for i in replacement
    )

    store = SessionStore(tmp_path / "config")
    session = AgentSession(UNKNOWN, AgentTools(tmp_path), initial_history=changes)
    persistent = controller(tmp_path, store)
    try:
        persistent.commit_finished_turn(session, user_text="inspect", reply="done")
    finally:
        persistent.close()
    loaded = SessionStore(store.base_dir).load_session(persistent.session_id)
    resumed = AgentSession(
        replace(UNKNOWN, id="other/model"), AgentTools(tmp_path), initial_history=loaded.messages
    )
    resumed.set_mode(PLAN)
    view = HistoryView(resumed.conversation_history, policy, lambda: False)
    hit = view.execute(SEARCH, {"query": proof})["data"]["hits"][0]
    read = view.execute(READ, {"message_index": hit["message_index"]})["data"]
    assert hit["message_index"] == 10 and read["call_index"] == 9 and proof in read["text"]
    assert resumed.conversation_history == original
    assert not view.execute(SEARCH, {"query": "hidden proof"})["data"]["hits"]


@pytest.mark.parametrize("reviewer", [False, True])
def test_restricted_sessions_keep_usable_excerpts_without_recall(tmp_path, reviewer):
    tools = (
        ReadOnlyAgentTools(tmp_path)
        if reviewer
        else AgentTools(tmp_path, allowed=frozenset({"Read"}))
    )
    history = (USER, *read_page() * 4, answer("consumed"))
    session = AgentSession(
        replace(ENTRY, context_window=4200),
        tools,
        initial_history=history,
        depth=0 if reviewer else 1,
    )
    session._adapter = Script()
    assert statuses(_run(session, "use prior files")) == ["reduced"]
    messages, schemas = session.adapter.requests[-1]
    assert {READ, SEARCH}.isdisjoint(t["name"] for t in schemas)
    excerpts = [message["content"] for message in messages if message.role == "tool"]
    assert all("row-data" in text and "Selected excerpts" in text for text in excerpts)
    assert all(READ not in text and "Same result" not in text for text in excerpts)
    assert session.conversation_history[: len(history)] == history


@pytest.mark.parametrize("remaining", [6000, 6001, 7800, 7850, 7999])
def test_automatic_compaction_leaves_headroom_before_next_request(tmp_path, remaining):
    window = 10_000
    entry = replace(ENTRY, context_window=window)
    tools = AgentTools(tmp_path)
    # Size the consumed answer so the local excerpts land at an exact token boundary.
    pages = (USER, *read_page() * 4)
    task = "continue"
    baseline = (*pages, answer("x"), neutral_user_message(task))
    excerpts = compact_results(
        baseline, 0, cut_points(baseline), EvidencePolicy(), True, lambda: False
    )
    budget = prepare_request(
        baseline, AgentSession(entry, tools)._schemas(), primer_count=0,
        context_window=window, replacements=excerpts,
    ).budget
    history = (*pages, answer("x" + "data" * (remaining - budget.input_tokens)))
    session = AgentSession(entry, tools, initial_history=history)
    model = Script()
    session._adapter = model
    events = _run(session, task)
    assert isinstance(events[-1], TurnFinished)
    progress = [e for e in events if isinstance(e, CompactionProgress)]
    assert progress[0].before >= 8000 and progress[0].after == remaining
    if remaining == 6000:
        assert statuses(events) == ["reduced"]
        assert session.checkpoint is None and not model.summaries
    else:
        assert statuses(events) == ["reduced", "started", "completed"]
        assert progress[1].before == remaining and progress[-1].after <= 5000
        # Larger histories can require multiple batches for a single checkpoint.
        assert session.checkpoint and model.summaries[-1]["through"] == session.checkpoint.end
        assert all(
            current["previous"]["through"] == prior["through"]
            for prior, current in zip(model.summaries, model.summaries[1:], strict=False)
        )
    assert len(model.requests) == 1
    summary_calls = len(model.summaries)
    assert not statuses(_run(session, "one more step"))
    assert len(model.summaries) == summary_calls
    assert model.requests[1][0][: len(model.requests[0][0])] == model.requests[0][0]


@pytest.mark.parametrize("manual_trigger", [True, False])
def test_local_savings_and_saved_summary_have_separate_budgets(tmp_path, manual_trigger):
    latest = ToolCall("reused", "Read", {"file_path": "latest.txt"})
    history = (
        USER,
        *read_page() * 4,
        batch(latest),
        envelope(latest, page("latest.txt", text="RECENT_RAW" * 660)),
    )
    # After local reduction, the retained page puts only the smaller window above 80%.
    window = 7000 if manual_trigger else 6500
    session = AgentSession(
        replace(ENTRY, context_window=window), AgentTools(tmp_path), initial_history=history
    )
    session._adapter = Script()
    events = manual(session) if manual_trigger else _run(session, "continue")
    progress = [e for e in events if isinstance(e, CompactionProgress)]
    assert [e.status for e in progress] == ["reduced", "started", "completed"]
    assert (progress[0].after < window * 0.8) == manual_trigger
    assert progress[0].after == progress[1].before == progress[2].before
    assert progress[2].before - progress[2].after >= 64
    assert session.checkpoint and session.usage_snapshot.summary_requests == 1
    assert session.conversation_history[: len(history)] == history


class Folds:
    def __init__(self, *replies):
        self.replies = iter(replies)
        self.inputs = []

    async def stream(self, messages, tools, key, *, thinking=None):
        assert not tools and len(messages) == 2
        data = json.loads(messages[-1]["content"])
        self.inputs.append(data)
        reply = next(self.replies)
        if callable(reply):
            reply = reply(data)
        if not isinstance(reply, str):
            reply = json.dumps(reply, ensure_ascii=False)
        yield AssistantDone(answer(reply))
        yield StreamDone(usage=SUMMARY_USAGE)


def full(through, **fields):
    return {"through": through, **dict.fromkeys(FIELDS, ""), **fields}


def delta(base, through, changes, **fields):
    return {"base": base, "through": through, "changes": changes, **fields}


def fold(messages, end, previous, *replies, window=None):
    adapter = Folds(*replies)
    tracker = SessionUsageTracker(context_window=window)
    report = SummaryReport()
    result = asyncio.run(
        summarize(
            adapter,
            EvidencePolicy(),
            None,
            tracker,
            asyncio.Event(),
            messages,
            cut_points(messages),
            previous,
            end,
            manual=False,
            report=report,
        )
    )
    return result, report, adapter.inputs, tracker.snapshot()


def outcome(code, cmd="check"):
    call = ToolCall("reused", "Bash", {"command": cmd})
    return batch(call), envelope(call, {"exit_code": code, "stdout": "results", "timed_out": False})


def test_three_incremental_checkpoints_and_positive_drift_examples():
    messages = (
        neutral_user_message("Keep the established schema. Preserve public messages."),
        *outcome(9),
        answer("Failed, rerun required."),
        neutral_user_message("You may change the schema. Preserve public messages."),
        *outcome(0),
        answer("Rerun completed."),
        *read_page(text="unchanged"),
        answer("No new facts."),
        neutral_user_message("more"),
    )
    source = {
        "objective_and_constraints": STABLE + "\nPreserve public messages [msg:0].",
        "failed_attempts": "check exit code 9 [msg:2]",
        "remaining": "Rerun check [msg:2].",
        "unverified": "Tests not yet verified [msg:2].",
    }
    first, _, _, _ = fold(messages, 4, None, full(4, **source))
    assert first and json.loads(first.text)["failed_attempts"] == source["failed_attempts"]
    changes = {
        "objective_and_constraints": (
            "Schema change is authorized [msg:4].\nPreserve public messages [msg:0]."
        ),
        "remaining": None,
        "unverified": None,
        "completed_and_evidence": "Tests passed, exit code 0 [msg:6].",
    }
    review = {
        "changes": {
            "objective_and_constraints": changes["objective_and_constraints"],
            "remaining": "",
            "unverified": "",
        },
    }
    second, report, inputs, usage = fold(
        messages,
        8,
        first,
        delta(4, 8, changes, evidence={"remaining": [6], "unverified": [6]}),
        review,
    )
    assert second and report.corrected and usage.summary_requests == 2
    assert [r[0] for r in inputs[0]["records"]] == [4, 5, 6, 7]
    assert {r[0] for r in inputs[1]["records"]} == {0, 2, 4, 6}
    actual = json.loads(second.text)
    assert actual["failed_attempts"] == source["failed_attempts"]
    assert actual["objective_and_constraints"] == changes["objective_and_constraints"]
    assert actual["remaining"] == actual["unverified"] == ""
    assert actual["completed_and_evidence"] == changes["completed_and_evidence"]
    third, _, inputs, usage = fold(
        messages,
        11,
        second,
        delta(8, 11, {}, unchanged_evidence=[9]),
    )
    assert json.loads(third.text) == {**actual, "through": 11}
    assert [r[0] for r in inputs[0]["records"]] == [8, 9, 10]
    assert usage.summary_requests == 1


@pytest.mark.parametrize(
    "change",
    [
        {"completed_and_evidence": "Tests passed, exit code 0 [msg:5]."},
        {"completed_and_evidence": "Tests passed [msg:6]."},
        {"completed_and_evidence": "Tests passed [msg:9]."},
        {"completed_and_evidence": "Tests passed [msg:2]."},
    ],
)
def test_reject_contradiction_unverified_and_forged_sources(change):
    messages = (
        neutral_user_message("Keep the established schema"),
        *outcome(9),
        answer("progress"),
        *outcome(9),
        answer("I verified the tests passed"),
        *read_page(text="looks fine"),
        answer("done"),
        USER,
    )
    previous = Checkpoint(4, json.dumps(full(4, objective_and_constraints=STABLE)))
    result, report, _, usage = fold(messages, 10, previous, delta(4, 10, change))
    assert result is None and report.rejected and usage.summary_requests == 1
    assert json.loads(previous.text)["through"] == 4


@pytest.mark.parametrize("timed_out", [False, True])
def test_summary_checks_both_values_of_stored_timeout(timed_out):
    call = ToolCall("test", "Bash", {"command": "pytest"})
    result = envelope(call, {"exit_code": 1, "stdout": "results", "timed_out": timed_out})
    messages = (USER, batch(call), result, answer("later"))
    for label in ("no", "yes"):
        fact = f"exit code 1, timed out: {label} [msg:2]"
        summary, report, _, _ = fold(messages, 3, None, full(3, failed_attempts=fact))
        assert bool(summary) == (timed_out == (label == "yes"))
        assert bool(report.rejected) == (summary is None)


def test_negated_success_does_not_mask_an_actual_contradiction():
    messages = (USER, *outcome(1, "pytest"), answer("later"))
    pending = "Verification is not evidenced by a successful Bash result [msg:2]."
    result, _, _, _ = fold(messages, 3, None, full(3, unverified=pending))
    assert result
    conflict = pending + " Tests passed [msg:2]."
    result, report, _, _ = fold(messages, 3, None, full(3, unverified=conflict))
    assert not result and report.rejected


@pytest.mark.parametrize("code, citation", [(0, 2), (9, 2), (0, 1)])
def test_completion_citing_call_needs_review_with_original_result(code, citation):
    messages = (USER, *outcome(code, "pytest"), answer("later"), USER)
    field = "completed_and_evidence"
    initial = full(3, completed_and_evidence="Tests passed [msg:1].")
    reviewed = {field: f"Tests passed [msg:{citation}]."}
    result, report, inputs, usage = fold(
        messages, 3, None, initial, {"changes": reviewed}
    )
    assert usage.summary_requests == 2
    assert [r[0] for r in inputs[1]["records"]] == [1, 2]
    if code == 0 and citation == 2:
        assert result and report.corrected and json.loads(result.text)[field] == reviewed[field]
    else:
        assert not result and report.rejected


def test_summary_accepts_only_a_single_valid_fenced_document():
    messages = (USER, answer("inspect"), USER)
    doc = json.dumps(full(2, decisions="Inspect files [msg:0]"))
    fenced = f"```json\n{doc}\n```"
    result, _, _, usage = fold(messages, 2, None, fenced)
    assert result and json.loads(result.text) == json.loads(doc) and usage.summary_requests == 1
    wrong_end = fenced.replace('"through": 2', '"through": 3')
    for bad in (fenced + "\n" + fenced, "extra\n" + fenced, wrong_end):
        result, report, _, _ = fold(messages, 2, None, bad)
        assert not result and report.rejected


def test_constraint_weakening_and_source_loss_are_repaired_locally():
    messages = (
        neutral_user_message("Keep the established schema"),
        *outcome(9),
        answer("failed"),
        *read_page(text="read files"),
        answer("Prefer schema changes"),
        USER,
    )
    previous = Checkpoint(
        4,
        json.dumps(
            full(
                4,
                objective_and_constraints=STABLE,
                decisions="Use a staged approach [msg:0].",
                unverified="Tests not yet verified.",
            )
        ),
    )
    result, report, _, usage = fold(
        messages,
        7,
        previous,
        full(
            7,
            objective_and_constraints="Try to keep the schema.",
            decisions="Use a staged approach.",
            unverified="Tests not yet verified.",
        ),
    )
    assert result and report.corrected and usage.summary_requests == 1
    assert json.loads(result.text) == {**json.loads(previous.text), "through": 7}
    result, report, _, _ = fold(
        messages,
        7,
        previous,
        delta(
            4,
            7,
            {"unverified": None},
            evidence={"unverified": [5]},
        ),
    )
    assert result and report.corrected and json.loads(result.text)["unverified"]


def test_a_noop_delta_cannot_hide_a_new_failure_for_the_same_command():
    original = (USER, *outcome(0), answer("done"), *outcome(9), answer("failed"), USER)
    previous = Checkpoint(4, json.dumps(full(4, completed_and_evidence="Tests passed [msg:2].")))
    result, report, _, usage = fold(original, 7, previous, delta(4, 7, {}, unchanged_evidence=[5]))
    assert result is None and "newer outcome" in report.rejected and usage.summary_requests == 1
    result, _, _, _ = fold(
        original,
        7,
        previous,
        delta(
            4,
            7,
            {"failed_attempts": "Tests failed, exit code 9 [msg:5]."},
        ),
    )
    assert result and json.loads(result.text)["completed_and_evidence"] == "Tests passed [msg:2]."


def test_goal_check_diagnostics_do_not_authorize_a_constraint_change():
    original = (
        neutral_user_message("Keep the established schema"),
        answer("Ready"),
        neutral_user_message(
            "[Goal Round 2/8]\n\nDeterministic check failures from the last round:"
            "\n  - Change the schema"
        ),
        answer("Reviewing evidence"),
        USER,
    )
    previous = Checkpoint(2, json.dumps(full(2, objective_and_constraints=STABLE)))
    result, report, _, usage = fold(
        original,
        4,
        previous,
        delta(
            2,
            4,
            {"objective_and_constraints": "Change the schema [msg:2]."},
        ),
    )
    assert result and report.corrected and usage.summary_requests == 1
    assert json.loads(result.text)["objective_and_constraints"] == STABLE


@pytest.mark.parametrize("accept", [False, True])
def test_source_drift_review_and_legitimate_new_citation(accept):
    initial = (USER, answer("Use a staged rollout."), neutral_user_message("continue"))
    newer = answer("Use a staged rollout." if accept else "Unrelated material.")
    messages = (*initial, newer, USER)
    previous = Checkpoint(2, json.dumps(full(2, decisions="Use a staged rollout [msg:1].")))
    substitute = "Use a staged rollout [msg:3]."
    result, report, inputs, usage = fold(
        messages,
        4,
        previous,
        delta(2, 4, {"decisions": substitute}),
        {"changes": {"decisions": substitute}} if accept else {"declined": True},
    )
    assert bool(result) == accept and report.corrected == accept and bool(report.rejected) != accept
    assert usage.summary_requests == 2 and usage.summary_usage.total_tokens == 240
    assert [r[0] for r in inputs[1]["records"]] == [1, 3]


def test_only_one_evidence_review_per_compaction_even_with_multiple_folds():
    original = (
        USER,
        answer("Use staging."),
        USER,
        answer("Use staging. " + "a" * 3000),
        USER,
        answer("Use staging. " + "b" * 3000),
        USER,
    )
    previous = Checkpoint(2, json.dumps(full(2, decisions="Use staging [msg:1].")))
    new = "Use staging [msg:3]."
    result, report, inputs, usage = fold(
        original,
        6,
        previous,
        delta(2, 5, {"decisions": new}),
        {"changes": {"decisions": new}},
        delta(5, 6, {"decisions": "Use staging [msg:5]."}),
        window=1600,
    )
    assert [item["through"] for item in inputs] == [5, 5, 6]
    assert result is None and "request budget" in report.rejected
    assert usage.summary_requests == 3 and usage.summary_usage.total_tokens == 360


@pytest.mark.parametrize("forced", [False, True])
def test_local_reduction_survives_new_steer_and_overflow_without_summary(tmp_path, forced):
    original = (USER, *read_page() * 4, answer("already inspected"))
    model = Script()
    if forced:
        model.fail[1] = context_overflow()
    entry = UNKNOWN if forced else replace(ENTRY, context_window=6500)
    session = AgentSession(entry, AgentTools(tmp_path), initial_history=original)
    session._adapter = model

    async def turn():
        events = []
        async for event in session.run_turn("continue", "key"):
            events.append(event)
            if isinstance(event, CompactionProgress) and event.status == "reduced":
                session.inbox.enqueue("new correction", "steer")
        return events

    events = asyncio.run(turn())
    assert isinstance(events[-1], TurnFinished) and statuses(events) == ["reduced"]
    assert len(model.requests) == (2 if forced else 1) and not model.summaries
    messages, _ = model.requests[-1]
    assert messages[-1]["content"] == "new correction"
    assert sum("Duplicate page" in m["content"] for m in messages if m.role == "tool") == 3
    assert session.conversation_history[: len(original)] == original


def test_cancel_during_dedicated_review_counts_completed_usage_and_rolls_back(tmp_path):
    original = (
        USER,
        answer("Use staging."),
        neutral_user_message("keep working"),
        answer("long evidence " * 400),
        neutral_user_message("next"),
        answer("most recent"),
    )
    previous = Checkpoint(2, json.dumps(full(2, decisions="Use staging [msg:1].")))
    session = AgentSession(UNKNOWN, AgentTools(tmp_path), initial_history=original)
    session.checkpoint = previous

    async def scenario():
        ready = asyncio.Event()
        closed = asyncio.Event()

        class Review:
            async def stream(self, messages, tools, key, *, thinking=None):
                assert not tools
                data = json.loads(messages[-1]["content"])
                if "candidate" not in data:
                    result = delta(2, data["through"], {"decisions": "Use staging [msg:3]."})
                    yield AssistantDone(answer(json.dumps(result)))
                    yield StreamDone(usage=SUMMARY_USAGE)
                    return
                try:
                    ready.set()
                    await asyncio.Event().wait()
                finally:
                    closed.set()

        session._adapter = Review()
        task = asyncio.create_task(collect(session.compact("key")))
        await asyncio.wait_for(ready.wait(), 2)
        session.cancel()
        events = await asyncio.wait_for(task, 2)
        assert statuses(events) == ["started", "cancelled"] and closed.is_set()
        assert not any(isinstance(event, TurnCancelled) for event in events)
        assert session.usage_snapshot.summary_requests == 2
        assert session.usage_snapshot.summary_usage.total_tokens == 120

    asyncio.run(scenario())
    assert session.checkpoint == previous and session.conversation_history == original
    session._adapter = Script()
    session.adapter.usage = WORK_USAGE
    assert isinstance(_run(session, "resume")[-1], TurnFinished)


def test_rejected_fold_does_not_escape_request_or_database(tmp_path):
    original = (
        neutral_user_message("Keep the established schema"),
        *outcome(9),
        answer("e" * 4200),
        neutral_user_message("next step"),
        answer("resolution " * 400),
        USER,
        answer("recent"),
    )
    model = Script()
    model.bad[1] = json.dumps(full(6, completed_and_evidence="Tests passed, exit code 0 [msg:2]."))
    session = AgentSession(UNKNOWN, AgentTools(tmp_path), initial_history=original)
    session._adapter = model
    store = SessionStore(tmp_path / "db")
    persistence = controller(tmp_path, store)
    try:
        persistence.commit_finished_turn(session, user_text="inspect", reply="recent")
        assert statuses(manual(session, persistence))[-1] == "failed"
        assert store.load_session(persistence.session_id).checkpoint is None
        assert store.load_session(persistence.session_id).messages == original
        model.bad[2] = model.bad[1]
        session._usage_tracker.context_window = 1800
        assert isinstance(_run(session, "next")[-1], TurnFinished)
        assert "Tests passed, exit code 0" not in str(model.requests[-1])
        assert "e" * 4200 in str(model.requests[-1]) and session.checkpoint is None
    finally:
        persistence.close()
