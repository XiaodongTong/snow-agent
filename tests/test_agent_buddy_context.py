"""Independent Buddy histories and main-chat evidence projection."""

import json

from snow_agent.core.agent_background import BG_ORPHANED_HEADER_PREFIX
from snow_agent.core.agent_buddy_context import BuddyTurn, buddy_history, main_references
from snow_agent.core.agent_context import cut_points
from snow_agent.core.agent_evidence import EvidencePolicy
from snow_agent.core.agent_images import ImagePart
from snow_agent.core.model_messages import (
    NeutralMessage,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolResultPart,
    neutral_user_message,
)


def test_buddy_reference_preserves_complete_batches_images_and_turn_anchors():
    policy = EvidencePolicy("private-test-key")
    picture = ImagePart(
        1,
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
        "+A8AAQUBAScY42YAAAAASUVORK5CYII=",
    )
    read = ToolCallPart("read-1", "Read", {"file_path": "case.md"}, "raw args")
    confidential = ToolCallPart("read-2", "Read", {"file_path": ".env"}, "raw args")
    proof = "a" * 8000 + "proof"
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
        NeutralMessage("assistant", (ThinkingPart("hidden"), read, confidential)),
        NeutralMessage("tool", (ToolResultPart("read-1", "Read", result),)),
        NeutralMessage("tool", (ToolResultPart("read-2", "Read", "private-env-output"),)),
        NeutralMessage("assistant", (TextPart("initial decision"),)),
        neutral_user_message("correction"),
        NeutralMessage("assistant", (TextPart("final decision"),)),
    )
    private = (
        neutral_user_message("what happened?"),
        NeutralMessage("assistant", (TextPart("private"),)),
    )
    history = buddy_history(main, [BuddyTurn(6, private)], policy)
    assert history[0].parts[-1] == picture
    assert cut_points(history) == (1, 4, 5, 6, 7, 8)
    assert history[5:7] == private
    assert "[Main chat · user · #6" in history[7]["content"]
    assert history[8]["content"].endswith("final decision")
    assert proof in history[2]["content"]
    assert history[1].parts[1].arguments == {"file_path": "case.md"}
    assert history[1].parts[2].arguments == {}
    assert ".env" not in repr(history)
    for secret in ("raw args", "hidden", "do not show", "private-env-output", "private-test-key"):
        assert secret not in repr(history)
    assert main[2].parts[0].thinking == "hidden"
    assert main_references(main, policy, 6) == history[7:]


def test_running_buddy_reference_never_leaves_unpaired_calls():
    main = (
        neutral_user_message("live question"),
        NeutralMessage(
            "assistant",
            (ToolCallPart("in-progress", "Read", {"file_path": "case.md"}, ""),),
        ),
    )
    refs = main_references(main, EvidencePolicy(), provisional=True)
    assert "Read" in refs[-1]["content"]
    assert cut_points((*refs, neutral_user_message("ask"))) == (1, 2)
