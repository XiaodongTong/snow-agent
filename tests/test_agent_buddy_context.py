"""Independent Buddy histories and main-chat evidence projection."""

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


def test_buddy_reference_only_passes_conclusions_and_preserves_turn_anchors(tmp_path):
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
            "assistant", (ThinkingPart("hidden"), TextPart("checking"), read, confidential),
        ),
        NeutralMessage("tool", (ToolResultPart("read-1", "Read", result),)),
        NeutralMessage("tool", (ToolResultPart("read-2", "Read", "private-env-output"),)),
        NeutralMessage(
            "assistant", (ThinkingPart("hidden"), TextPart("initial decision private-test-key")),
        ),
        neutral_user_message("correction"),
        NeutralMessage("assistant", (TextPart("final decision"),)),
    )
    private = (
        neutral_user_message("what happened?"),
        NeutralMessage("assistant", (TextPart("private"),)),
    )
    history = buddy_history(main, [BuddyTurn(6, private)], policy)
    assert cut_points(history) == (1, 2, 3)
    assert history[0]["content"].endswith("initial decision [redacted]")
    assert "line 6" in history[0]["content"]
    assert history[1:3] == private
    assert history[3]["content"].endswith("final decision")
    assert main_references(main, policy, 6) == history[3:]
    for text in ("checking", "request", "proof", "correction", "ImagePart", "ToolCallPart",
                 "ToolResultPart", "hidden", "private-test-key"):
        assert text not in repr(history)
    assert main[2].parts[0].thinking == "hidden"

    store = SessionStore(tmp_path)
    sid = new_session_id()
    store.commit_turn(
        session_id=sid, cwd=str(tmp_path), model_id="test", thinking=None, files=(),
        user_text="request", reply="final decision", delta_messages=main,
    )
    view = BuddyHistoryView(store, sid, len(main), policy)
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
        lines = []
        offset = 1
        while True:
            page = tools.execute("Read", {"file_path": path, "message_line": 4, "offset": offset})
            assert page["ok"]
            lines.extend(json.loads(line["text"]) for line in page["data"]["lines"])
            if not page["data"]["truncated"]:
                break
            offset = page["data"]["next"]
        assert offset > 1
        results = [line for line in lines if line["role"] == "tool"]
        assert all(line["line"] == 4 and line["call_index"] == 2 for line in results)
        assert proof in "".join(line["text"] for line in results)
        assert lines[-1]["line"] == 8
        assert "request" in str(tools.execute("Read", {"file_path": path, "limit": 1}))
        for secret in ("raw args", "hidden", "do not show", "private-env-output",
                       "private-test-key", "future", ".env"):
            assert secret not in repr(lines)
        (tmp_path / "linked").symlink_to(view.path)
        (view.path.parent / "other.jsonl").write_text("hidden")
        for target in (path, str(tmp_path)):
            grep = tools.execute("Grep", {"path": target, "pattern": "hidden|private-env-output"})
            assert grep["ok"] and not grep["data"]["matches"]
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
    assert main_references(main, EvidencePolicy()) == ()
