"""Independent Buddy histories and on-demand access to committed main-chat JSONL."""

import json

from snow_agent.core.agent_background import BG_ORPHANED_HEADER_PREFIX
from snow_agent.core.agent_buddy_context import (
    BuddyHistoryView,
    BuddyTurn,
    buddy_history,
    main_references,
)
from snow_agent.core.agent_capability_tools import AgentTools
from snow_agent.core.agent_context import cut_points
from snow_agent.core.agent_evidence import EvidencePolicy
from snow_agent.core.agent_images import ImagePart
from snow_agent.core.agent_session_codec import new_session_id
from snow_agent.core.agent_session_store import SessionStore
from snow_agent.core.model_messages import (
    NeutralMessage,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolResultPart,
    neutral_user_message,
)


def test_buddy_questions_replies_and_full_jsonl_lookup(tmp_path):
    policy = EvidencePolicy("private-test-key")
    picture = ImagePart(
        1,
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
        "+A8AAQUBAScY42YAAAAASUVORK5CYII=",
    )
    read = ToolCallPart("read-1", "Read", {"file_path": "case.md"}, "raw args")
    confidential = ToolCallPart("read-2", "Read", {"file_path": ".env"}, "raw args")
    proof = "字" * 22000 + "proof"
    result = json.dumps(
        {
            "ok": True,
            "data": {
                "path": "case.md",
                "lines": [
                    {"line": 1, "text": "password: do not show"},
                    {"line": 2, "text": proof},
                ],
            },
        }
    )
    main = (
        neutral_user_message(BG_ORPHANED_HEADER_PREFIX + "1]"),
        NeutralMessage("user", (TextPart("request private-test-key"), picture)),
        NeutralMessage(
            "assistant", (ThinkingPart("saved-thinking"), TextPart("checking"), read, confidential),
        ),
        NeutralMessage("tool", (ToolResultPart("read-1", "Read", result),)),
        NeutralMessage("tool", (ToolResultPart("read-2", "Read", "private-env-output"),)),
        NeutralMessage(
            "assistant",
            (ThinkingPart("saved-thinking"), TextPart("initial decision private-test-key")),
        ),
        neutral_user_message("correction\nsecond line"),
        NeutralMessage("assistant", (TextPart("final decision"),)),
    )
    private = (
        neutral_user_message("what happened?"),
        NeutralMessage("assistant", (TextPart("private"),)),
    )
    history = buddy_history(main, [BuddyTurn(6, private)], policy)
    assert cut_points(history) == (1, 2, 3, 4, 5)
    assert history[0].role == "user"
    assert "line 2" in history[0]["content"] and "request [redacted]" in history[0]["content"]
    assert history[1]["content"].endswith("initial decision [redacted]")
    assert "line 6" in history[1]["content"]
    assert history[2:4] == private
    assert history[4]["content"].endswith("correction\nsecond line")
    assert history[5]["content"].endswith("final decision")
    assert main_references(main, policy, 6) == history[4:]
    for text in (
        "checking", "proof", "ImagePart", "ToolCallPart", BG_ORPHANED_HEADER_PREFIX,
        "ToolResultPart", "saved-thinking", "private-test-key",
    ):
        assert text not in repr(history)

    store = SessionStore(tmp_path)
    sid = new_session_id()
    store.commit_turn(
        session_id=sid, cwd=str(tmp_path), model_id="test", thinking=None, files=(),
        user_text="request", reply="final decision", delta_messages=main,
    )
    view = BuddyHistoryView(store, sid, len(main))
    tools = AgentTools(tmp_path, allowed=frozenset({"Read", "Grep"}), history_lines=view.lines)
    try:
        # Freeze lookup at submission even though the main chat later advances.
        store.commit_turn(
            session_id=sid, cwd=str(tmp_path), model_id="test", thinking=None, files=(),
            user_text="future request", reply="future answer",
            delta_messages=(neutral_user_message("future request"),
                            NeutralMessage("assistant", (TextPart("future answer"),))),
        )
        path = str(view.path)
        original = view.path.read_text().splitlines()
        page = tools.execute("Read", {"file_path": path, "limit": 3})
        assert [row["text"] for row in page["data"]["lines"]] == original[:3]
        parts = json.loads(page["data"]["lines"][2]["text"])["parts"]
        assert parts[0]["thinking"] == "saved-thinking"
        assert parts[2]["raw_args"] == "raw args"

        chunks = []
        offset = 1
        while True:
            page = tools.execute("Read", {"file_path": path, "message_line": 4, "offset": offset})
            assert page["ok"]
            chunks.extend(line["text"] for line in page["data"]["lines"])
            if not page["data"]["truncated"]:
                break
            offset = page["data"]["next"]
        assert offset > 1
        assert "".join(chunks) == "".join(original[3:len(main)])
        assert "future request" not in "".join(chunks)
        (tmp_path / "linked").symlink_to(view.path)
        (view.path.parent / "other.jsonl").write_text("other-session")
        (view.path.parent / "b-0123456789abcdef.jsonl").write_text("private-buddy-jsonl")
        for target in (path, str(tmp_path)):
            grep = tools.execute("Grep", {
                "path": target,
                "pattern": "saved-thinking|other-session|private-buddy-jsonl|future request",
            })
            assert grep["ok"] and grep["data"]["matches"]
            assert all("saved-thinking" in m["text"] for m in grep["data"]["matches"])
        view.path.write_text("raw unverified record")
        failure = tools.execute("Read", {"file_path": path})
        assert failure["error"]["code"] == "history_unavailable"
        assert "raw unverified" not in str(failure)
    finally:
        tools.close()


def test_running_buddy_reference_never_leaves_unpaired_calls():
    main = (
        neutral_user_message("live question"),
        NeutralMessage(
            "assistant",
            (ToolCallPart("in-progress", "Read", {"file_path": "case.md"}, ""),),
        ),
    )
    refs = main_references(main, EvidencePolicy(), pending=True)
    assert len(refs) == 1 and refs[0]["content"].endswith("live question")
    assert "in progress" in refs[0]["content"]
