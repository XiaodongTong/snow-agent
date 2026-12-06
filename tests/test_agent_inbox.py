"""SessionInbox: steer / queue channels, priorities and recall for one session."""

from __future__ import annotations

import pytest

from snow_agent.core.agent_inbox import Delivery, InboxItem, SessionInbox


def test_enqueue_rejects_empty_text_and_unknown_delivery() -> None:
    inbox = SessionInbox()
    with pytest.raises(ValueError):
        inbox.enqueue("")
    with pytest.raises(ValueError):
        inbox.enqueue("   \n\t ")
    with pytest.raises(ValueError):
        inbox.enqueue("text", delivery="fifo")  # type: ignore[arg-type]
    assert not inbox


def test_enqueue_assigns_monotonic_ids_and_keeps_channels() -> None:
    inbox = SessionInbox()
    first = inbox.enqueue("a", delivery="steer")
    second = inbox.enqueue("b")
    third = inbox.enqueue("c", delivery="steer")
    assert (first.id, second.id, third.id) == (1, 2, 3)
    assert first.delivery == "steer" and second.delivery == "queue"
    assert [item.text for item in inbox.pending_steers] == ["a", "c"]
    assert [item.text for item in inbox.pending_queues] == ["b"]
    assert [item.text for item in inbox.pending_items] == ["a", "c", "b"]
    assert inbox.has_steers and inbox.has_queues and inbox.has_pending
    assert len(inbox) == 3 and bool(inbox)


def test_drain_steers_is_fifo_atomic_and_idempotent() -> None:
    inbox = SessionInbox()
    first = inbox.enqueue("s1", delivery="steer")
    second = inbox.enqueue("s2", delivery="steer")
    inbox.enqueue("q1")
    drained = inbox.drain_steers()
    assert drained == (first, second)
    assert not inbox.has_steers
    assert [item.text for item in inbox.pending_queues] == ["q1"]  # untouched
    assert inbox.drain_steers() == ()  # idempotent


def test_pop_next_turn_prefers_steers_then_queues_fifo() -> None:
    inbox = SessionInbox()
    assert inbox.pop_next_turn() is None
    first = inbox.enqueue("s1", delivery="steer")
    inbox.enqueue("s2", delivery="steer")
    first_queue = inbox.enqueue("q1")
    second_queue = inbox.enqueue("q2")
    assert inbox.pop_next_turn() == first
    assert inbox.pop_next_turn().text == "s2"
    assert inbox.pop_next_turn() == first_queue
    assert inbox.pop_next_turn() == second_queue
    assert inbox.pop_next_turn() is None


def test_recall_latest_pops_reverse_submission_order() -> None:
    inbox = SessionInbox()
    inbox.enqueue("q1")
    inbox.enqueue("s1", delivery="steer")
    inbox.enqueue("q2")
    assert inbox.recall_latest().text == "q2"
    assert inbox.recall_latest().text == "s1"
    assert inbox.recall_latest().text == "q1"
    assert inbox.recall_latest() is None


def test_promote_oldest_queue_moves_to_steer_tail() -> None:
    inbox = SessionInbox()
    assert inbox.promote_oldest_queue() is None
    inbox.enqueue("s1", delivery="steer")
    first = inbox.enqueue("q1")
    inbox.enqueue("q2")
    promoted = inbox.promote_oldest_queue()
    assert promoted == InboxItem(first.id, "q1", "steer")  # id and text survive
    assert [item.text for item in inbox.pending_items] == ["s1", "q1", "q2"]
    assert [item.text for item in inbox.pending_queues] == ["q2"]


def test_promote_to_steer_by_id_returns_none_for_unknown() -> None:
    inbox = SessionInbox()
    inbox.enqueue("q1")
    second = inbox.enqueue("q2")
    assert inbox.promote_to_steer(999) is None
    promoted = inbox.promote_to_steer(second.id)
    assert promoted == InboxItem(second.id, "q2", "steer")
    # steers come first in priority order, the untouched queue stays behind
    assert [item.text for item in inbox.pending_items] == ["q2", "q1"]


def test_clear_returns_everything_and_empties_the_inbox() -> None:
    inbox = SessionInbox()
    inbox.enqueue("s1", delivery="steer")
    inbox.enqueue("q1")
    items = inbox.clear()
    assert [item.text for item in items] == ["s1", "q1"]
    assert not inbox and inbox.pending_items == ()


def test_delivery_literal_accepts_only_steer_and_queue() -> None:
    # Static typing contract: the Delivery alias names exactly two channels.
    assert Delivery.__args__ == ("steer", "queue")  # type: ignore[attr-defined]


def test_inbox_item_is_frozen() -> None:
    item = InboxItem(id=1, text="t", delivery="steer")
    with pytest.raises(Exception):  # noqa: B017 - FrozenInstanceError subclasses AttributeError
        item.text = "other"  # type: ignore[misc]


def test_task_text_rides_with_the_item_through_promotion() -> None:
    """An explicit /{skill} command keeps the typed text for display and
    carries what the model receives separately; promotion keeps both."""
    inbox = SessionInbox()
    plain = inbox.enqueue("q1")
    assert plain.task_text is None and plain.model_text() == "q1"
    body = "/extra go\n\n<skill body>"
    skilled = inbox.enqueue("/extra go", task_text=body)
    assert skilled.text == "/extra go" and skilled.model_text() == body
    first = inbox.promote_oldest_queue()
    assert (first.text, first.task_text) == ("q1", None)
    promoted = inbox.promote_oldest_queue()
    assert promoted is not None
    assert (promoted.text, promoted.task_text, promoted.delivery) == (
        "/extra go",
        body,
        "steer",
    )
    with pytest.raises(ValueError):
        inbox.enqueue("q2", task_text="   ")
