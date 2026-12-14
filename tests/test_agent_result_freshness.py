"""Historical tool results are shortened only when their later evidence supports it."""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import replace

import pytest

from snow_agent.core.agent_capability_tools import AgentTools
from snow_agent.core.agent_context import cut_points, prepare_request
from snow_agent.core.agent_events import CompactionProgress, TurnFinished
from snow_agent.core.agent_evidence import EvidencePolicy
from snow_agent.core.agent_history import HistoryView
from snow_agent.core.agent_loop import AgentSession
from snow_agent.core.agent_result_compaction import compact_results
from snow_agent.core.agent_session_codec import serialize_message
from snow_agent.core.agent_tools import WorkspaceTools
from snow_agent.core.model_messages import ToolCall, neutral_user_message
from test_agent_compaction import Script, answer, statuses
from test_agent_context import ENTRY, USER, _run
from test_agent_history import batch, result

LONG = "chronological evidence text " * 157


class History:
    def __init__(self):
        self.messages = [USER]

    def put(self, name, args, data=None, *, payload=None):
        call = ToolCall("reused", name, args)
        if payload is None:
            payload = {"ok": True, "data": data}
        self.messages.extend((batch(call), result(call, json.dumps(payload, ensure_ascii=False))))
        return len(self.messages) - 1

    def execute(self, tools, name, **args):
        payload = tools.execute(name, args)
        assert payload["ok"], payload
        return self.put(name, args, payload=payload)

    def read(self, path, text, *, start=1, limit=1, total=None, truncated=False):
        data = {
            "path": path,
            "start_line": start,
            "lines": [{"line": start, "text": text}],
            "truncated": truncated,
        }
        data.update({"next": start + 1} if truncated else {"total_lines": total or start})
        return self.put("Read", {"file_path": path, "offset": start, "limit": limit}, data)

    def write(self, path, content, *, change="modified"):
        return self.put(
            "Write",
            {"file_path": path, "content": content},
            {"path": path, "change": change, "bytes": len(content.encode())},
        )

    def grep(self, rows, *, truncated=False, **args):
        data = {
            "files": [],
            "matches": [
                {"path": path, "line": number, "text": value} for path, number, value in rows
            ],
            "truncated": truncated,
        }
        return self.put("Grep", {"pattern": "needle", **args}, data)

    def glob(self, paths, *, truncated=False, **args):
        return self.put(
            "Glob", {"pattern": "src/**/*.py", **args}, {"paths": paths, "truncated": truncated}
        )

    def bash(self, command, stdout="", *, exit_code=0, stderr="", **kwargs):
        args = {"command": command, **kwargs.pop("args", {})}
        return self.put(
            "Bash",
            args,
            {
                "exit_code": exit_code,
                "stdout": stdout,
                "stderr": stderr,
                "timed_out": False,
                "truncated": False,
                **kwargs,
            },
        )

    def web(self, query, snippets, *, provider="exa", **args):
        data = {
            "query": query.strip(),
            "provider": provider,
            "fell_back": False,
            "failed": [],
            "results": [
                {"title": f"Page {i}", "url": f"https://example.invalid/{i}", "snippet": snippet}
                for i, snippet in enumerate(snippets)
            ],
        }
        return self.put("WebSearch", {"query": query, **args}, data)

    def finish(self):
        return (*self.messages, answer("Results consumed"))

    def compact(self, **kwargs):
        original = self.finish()
        options = {"recall": True, "cancelled": lambda: False, **kwargs}
        return compact_results(original, 0, cut_points(original), EvidencePolicy(), **options)


def test_real_edit_detects_local_change_and_keeps_other_read_pages(tmp_path):
    tools = WorkspaceTools(tmp_path)
    old = f"OLD_BEGIN {LONG}"
    (tmp_path / "example.txt").write_text(f"stable before {LONG}\n{old}\nstable after {LONG}\n")
    h = History()
    first = h.execute(tools, "Read", file_path="example.txt", offset=1, limit=1)
    middle = h.execute(tools, "Read", file_path="example.txt", offset=2, limit=1)
    last = h.execute(tools, "Read", file_path="example.txt", offset=3, limit=1)
    two_lines = h.execute(tools, "Read", file_path="example.txt", offset=2, limit=2)
    edit = h.execute(tools, "Edit", file_path="example.txt", old_string=old, new_string="updated")
    compacted = {i: m["content"] for i, m in h.compact().items()}
    assert "successful Edit changed this text" in compacted[middle]
    assert f"[msg:{edit}]" in compacted[middle] and "example.txt, lines 2-2" in compacted[middle]
    assert "Continue reading with offset: 3" in compacted[middle]
    assert "OLD_BEGIN" not in compacted[two_lines]
    assert f"3: stable after {LONG}" in compacted[two_lines]
    assert all("superseded" not in compacted.get(i, "") for i in (first, last))
    assert edit not in compacted
    assert "OLD_BEGIN" in h.messages[middle]["content"]


def test_edit_spanning_pages_requires_complete_anchors(tmp_path):
    tools = WorkspaceTools(tmp_path)
    old = f"old head {LONG}\nold tail {LONG}"
    (tmp_path / "example.txt").write_text(f"{old}\nkeep this exact line\n")
    h = History()
    partial = h.execute(tools, "Read", file_path="example.txt", limit=1)
    whole = h.execute(tools, "Read", file_path="example.txt")
    edited = h.execute(tools, "Edit", file_path="example.txt", old_string=old, new_string="merged")
    output = h.compact()
    assert "superseded" not in output[partial]["content"]
    assert (
        f"Stored line(s) 1-2 superseded: a successful Edit changed this text [msg:{edited}]"
        in (output[whole]["content"])
    )
    assert "3: keep this exact line" in output[whole]["content"]


def test_unrelated_later_edits_do_not_hide_an_earlier_matching_change():
    h = History()
    old = h.read("example.txt", "exact old line " + LONG)
    proof = h.put(
        "Edit",
        {"file_path": "example.txt", "old_string": "exact old line", "new_string": "new"},
        {"path": "example.txt", "change": "modified", "replacements": 1},
    )
    for i in range(12):
        h.put(
            "Edit",
            {"file_path": "example.txt", "old_string": f"other line {i}", "new_string": "new"},
            {"path": "example.txt", "change": "modified", "replacements": 1},
        )
    assert f"successful Edit changed this text [msg:{proof}]" in h.compact()[old]["content"]


def test_real_write_ends_old_pages_but_preserves_identical_lines(tmp_path):
    tools = WorkspaceTools(tmp_path)
    (tmp_path / "example.txt").write_text(f"kept {LONG}\nobsolete {LONG}\nlast {LONG}\n")
    h = History()
    whole = h.execute(tools, "Read", file_path="example.txt")
    later_page = h.execute(tools, "Read", file_path="example.txt", offset=3, limit=1)
    w = h.execute(tools, "Write", file_path="example.txt", content=f"kept {LONG}\nnew line\n")
    unchanged = h.execute(tools, "Read", file_path="example.txt", limit=1)
    h.execute(tools, "Write", file_path="example.txt", content=f"kept {LONG}\nnew line\n")
    out = {i: m["content"] for i, m in h.compact().items()}
    assert f"overwritten by Write [msg:{w + 4}]" in out[whole]
    assert "Stored line(s) 2-3" in out[whole] and f"1: kept {LONG}" in out[whole]
    assert "last" not in out[later_page] and "Stored line(s) 3" in out[later_page]
    assert "superseded" not in out.get(unchanged, "")


def test_changed_reread_requires_same_range_and_trustworthy_lines():
    h = History()
    first = h.read("example.txt", "OLD_PAGE " + LONG, start=1, truncated=True)
    other = h.read("example.txt", "OTHER_PAGE " + LONG, start=2, truncated=True)
    width = h.read("example.txt", "DIFFERENT_WINDOW " + LONG, start=1, limit=2)
    newest = h.read("example.txt", "LATEST_PAGE " + LONG, start=1, truncated=True)
    h.put(
        "Read",
        {"file_path": "example.txt", "offset": 2, "limit": 1},
        {
            "path": "example.txt",
            "start_line": 2,
            "lines": [{"line": 2, "text": "PREFIX"}],
            "next": 3,
            "truncated": True,
            "note": "A line longer than a page was cut.",
        },
    )
    output = h.compact()
    assert f"same Read range returned different content [msg:{newest}]" in output[first]["content"]
    assert newest not in output
    assert all("superseded" not in output[i]["content"] for i in (other, width))
    assert "HistoryRead" not in h.compact(recall=False)[first]["content"]


@pytest.mark.parametrize("mutation", ["Write", "Edit"])
def test_grep_preserves_full_unaffected_matches_in_same_file_and_other_files(mutation):
    hit = f"needle old {LONG[:1250]}"
    untouched = "needle sibling " + LONG[:400]
    other = "needle other " + LONG[:700]
    h = History()
    old = h.grep([("src/a.py", 1, hit), ("src/a.py", 2, untouched), ("src/b.py", 9, other)])
    if mutation == "Write":
        change = h.write("src/a.py", f"new\n{untouched}\n")
    else:
        change = h.put(
            "Edit",
            {"file_path": "src/a.py", "old_string": hit, "new_string": "new"},
            {"path": "src/a.py", "change": "modified", "replacements": 1},
        )
    h.write("src/unrelated.py", "unrelated")
    text = h.compact()[old]["content"]
    assert "src/a.py: 1 historical match needs rechecking" in text
    assert f"[msg:{change}]" in text and hit not in text
    assert f"src/a.py:2: {untouched}" in text and f"src/b.py:9: {other}" in text


def test_grep_only_complete_same_query_can_supersede_the_whole_result():
    old_rows = [("src/a.py", i, f"needle {i} {LONG[:230]}") for i in range(1, 31)]
    h = History()
    old = h.grep(old_rows)
    newest = h.grep([("src/b.py", 5, "new needle")])
    assert f"updated result [msg:{newest}]" in h.compact()[old]["content"]
    assert newest not in h.compact()

    for changed in ({"truncated": True}, {"ignore_case": True}, {"path": "src/sub"}):
        h = History()
        old = h.grep(old_rows)
        h.grep([("src/b.py", 5, "new needle")], **changed)
        assert "updated result" not in h.compact()[old]["content"]


def test_grep_partial_latest_result_cannot_reintroduce_invalid_matches_as_current():
    rows = [("src/a.py", i, f"needle {i} {LONG[:310]}") for i in range(1, 25)]
    h = History()
    old = h.grep(rows)
    newer = h.grep(rows[:-1])
    overwrite = h.write("src/a.py", "no matches here\n")
    output = h.compact()
    assert all(
        f"overwritten by Write [msg:{overwrite}]" in output[i]["content"] for i in (old, newer)
    )
    assert "updated result" not in output[old]["content"]


def test_glob_confirmed_creation_missing_and_rename_preserve_history(tmp_path):
    h = History()
    paths = (
        "src/deleted.py",
        "src/renamed.py",
        "src/unknown.py",
        "src/missing.py",
        *(f"src/deep/{'long-' * 4}path_{i}.py" for i in range(155)),
    )
    old = h.glob(list(paths))
    delete = h.bash("git rm -- src/deleted.py")
    move = h.bash("mv ./src/renamed.py src/replacement.py")
    observed_target = h.read("src/replacement.py", "renamed content")
    created = h.write("src/deep/created.py", "hello", change="created")
    h.write("other/irrelevant.py", "hello", change="created")
    h.write("src/deep/.hidden.py", "hello", change="created")
    h.bash("rm src/unknown.py || true")
    h.bash("git rm --cached src/unknown.py")
    h.bash("rm src/unknown.py", exit_code=1)
    tools = WorkspaceTools(tmp_path)
    args = {"file_path": "src/missing.py"}
    observed_missing = h.put("Read", args, payload=tools.execute("Read", args))
    text = h.compact()[old]["content"]
    assert f"src/deleted.py was removed [msg:{delete}]" in text
    assert f"src/renamed.py was moved from this path [msg:{move}]" in text
    assert f"src/missing.py was reported missing by Read [msg:{observed_missing}]" in text
    assert f"src/deep/created.py was created by Write after this listing [msg:{created}]" in text
    assert f"src/replacement.py was observed in [msg:{observed_target}] following a move" in text
    assert f"following a move [msg:{move}] after this listing" in text
    assert "Refresh Glob to check inclusion" in text
    assert "src/unknown.py" in text and "irrelevant.py" not in text and ".hidden.py" not in text
    assert "Entries under src/deep/" in text
    assert all(f"{'long-' * 4}path_{i}.py" in text for i in range(155))
    assert "src/deleted.py" in h.messages[old]["content"]


def test_glob_refresh_distinguishes_complete_same_scope_from_limited_or_other_query():
    old_paths = [f"src/foo-{i}-{'old' * 6}.py" for i in range(160)]
    for changed, replaces in (({}, True), ({"path": "docs"}, False), ({"truncated": True}, False)):
        h = History()
        old = h.glob(old_paths)
        new = h.glob(["src/new.py"], **changed)
        selected = h.compact()[old]["content"]
        assert (f"updated result [msg:{new}]" in selected) == replaces
        assert "was removed" not in selected


@pytest.mark.parametrize("command", ["git status --short", "git --no-pager diff --stat"])
def test_bash_git_snapshot_and_scope_guards(command):
    h = History()
    old = h.bash(command, LONG, args={"workdir": "src", "timeout": 60})
    wrong_dir = h.bash(command, LONG, args={"workdir": "tests", "timeout": 60})
    wrong_wait = h.bash(command, LONG, args={"workdir": "src", "timeout": 40})
    new = h.bash(command, "latest", args={"workdir": "src", "timeout": 60})
    output = {i: m["content"] for i, m in h.compact().items()}
    assert f"workspace snapshot superseded by rerun (exit 0) [msg:{new}]" in output[old]
    assert "chronological evidence text" not in output[old]
    assert all("superseded" not in output[i] for i in (wrong_dir, wrong_wait))


def test_bash_test_rerun_retains_specific_failure_and_rejects_ambiguous_replacements():
    h = History()
    output = "\n".join(
        [
            "begin",
            *["routine detail"] * 95,
            "AssertionError: required customer count was 3",
            *["tail detail"] * 95,
            "end",
        ]
    )
    failed = h.bash(
        "python -m pytest tests/test_count.py -q",
        output,
        exit_code=1,
        stderr="fixture cleanup completed",
    )
    latest = h.bash("python -m pytest tests/test_count.py -q", "1 passed")
    text = h.compact()[failed]["content"]
    assert f"failed (exit 1); rerun exited 0 [msg:{latest}]" in text
    assert "AssertionError: required customer count was 3" in text
    assert "fixture cleanup completed" in text
    assert f"HistoryRead(message_index={failed})" in text

    for other in (
        {"timed_out": True},
        {"exit_code": 5},
        {"exit_code": 127},
        {"truncated": True},
        {"backgrounded": True},
        {"args": {"workdir": "not-the-same"}},
    ):
        h = History()
        older = h.bash("pytest -q", output, exit_code=1)
        h.bash("pytest -q", "unknown newer outcome", **other)
        assert "rerun exited" not in h.compact()[older]["content"]

    for command in ("echo checks", "cat results.txt", "pytest -q | tee results", "pytest --help"):
        h = History()
        older = h.bash(command, output)
        h.bash(command, "new output")
        assert "superseded" not in h.compact()[older]["content"]


def test_websearch_requires_same_query_and_returned_items_even_after_provider_change():
    h = History()
    same = ["alpha " + LONG[:950], "beta " + LONG[:950]]
    old = h.web(" context test ", same)
    same_query_changed = h.web("context test", ["modified " + LONG[:950], same[1]])
    same_content_other_query = h.web("different query", same)
    other_limit = h.web("context test", same, limit=2)
    representative = h.web("context test", same, provider="tavily", limit=5)
    compacted = h.compact()
    assert set(compacted) == {old}
    assert "via exa" in compacted[old]["content"]
    assert (
        f"Duplicate search details omitted. Same result as [msg:{representative}]"
        in compacted[old]["content"]
    )
    assert all(
        i not in compacted
        for i in (same_query_changed, same_content_other_query, representative, other_limit)
    )
    assert "HistoryRead" not in h.compact(recall=False)[old]["content"]


def test_work_request_savings_and_recall_of_older_evidence(tmp_path, monkeypatch):
    h = History()
    previous = h.read("report.txt", "ORIGINAL_REPORT " + LONG)
    h.write("report.txt", "current report\n")
    status = h.bash("git diff", "OBSOLETE_DIFF " + LONG)
    h.bash("git diff", "new diff")
    query = ["ORIGINAL_SNIPPET " + LONG[:2000]] * 3
    web = h.web("historical tool results", query)
    h.web("historical tool results", query)
    original = h.finish()
    snapshot = deepcopy(original)
    model = Script()
    entry = replace(ENTRY, context_window=9000)
    tools = AgentTools(tmp_path)
    session = AgentSession(entry, tools, initial_history=original)
    session._adapter = model

    def unexpected(*_):
        pytest.fail("compaction must not execute a tool")

    monkeypatch.setattr(tools, "execute", unexpected)
    task = "continue with the current workspace"
    baseline = prepare_request(
        (*original, neutral_user_message(task)),
        session._schemas(),
        primer_count=0,
        context_window=entry.context_window,
    )
    events = _run(session, task)
    assert isinstance(events[-1], TurnFinished) and statuses(events) == ["reduced"]
    reduction = next(e for e in events if isinstance(e, CompactionProgress))
    actual, schemas = model.requests[0]
    recomputed = prepare_request(
        actual, schemas, primer_count=0, context_window=entry.context_window
    )
    assert reduction.before == baseline.budget.input_tokens >= 7200
    assert reduction.after == recomputed.budget.input_tokens < 7200
    assert reduction.before - reduction.after >= 2000
    assert reduction.reduced_results == 3 and not model.summaries
    for i in (previous, status, web):
        assert serialize_message(actual[i]) == serialize_message(original[i])
        assert f"HistoryRead(message_index={i})" in actual[i]["content"]
    history = HistoryView(session.conversation_history, EvidencePolicy(), lambda: False)
    for i, marker in (
        (previous, "ORIGINAL_REPORT"),
        (status, "OBSOLETE_DIFF"),
        (web, "ORIGINAL_SNIPPET"),
    ):
        retrieved = history.execute("HistoryRead", {"message_index": i})
        assert marker in retrieved["data"]["text"]
        search = history.execute("HistorySearch", {"query": marker})
        assert any(hit["message_index"] == i for hit in search["data"]["hits"])
    assert session.conversation_history[: len(original)] == original == snapshot
    print(
        f"freshness: {reduction.before} -> {reduction.after}; "
        f"{reduction.reduced_results} results; {len(model.summaries)} summaries"
    )
