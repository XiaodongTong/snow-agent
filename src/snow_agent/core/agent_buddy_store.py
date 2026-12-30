"""Private Buddy turns share the parent lock and reference its immutable history.

A thread has no writable chat entry. Only an explicit fork materializes a
normal session. The preview pins the exact prefix to copy even if the parent
has made progress in another terminal since the preview opened.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from .agent_buddy_context import BuddyTurn
from .agent_models import ThinkingChoice
from .agent_session_codec import (
    count_tool_calls,
    derive_session_summary,
    derive_session_title,
    derive_turn_preview,
    new_buddy_id,
    new_session_id,
    serialize_message,
    serialize_thinking,
    validate_buddy_id,
)
from .agent_session_jsonl import indexed_write, read_buddy_messages
from .agent_session_schema import ensure_supported_version, initialize_session_schema, next_seq
from .agent_session_store import ReplayTurn, SessionStore, now_iso
from .errors import SnowError
from .model_messages import NeutralMessage, TextPart, neutral_user_message


@dataclass(frozen=True)
class BuddyPreview:
    buddy_id: str
    name: str
    parent_id: str
    title: str
    model_id: str
    turns: tuple[ReplayTurn, ...]


@contextmanager
def _connection(store: SessionStore, *, write: bool = False):
    try:
        if not write and not store.db_path.exists():
            raise SnowError("session_not_found", "No saved Buddy conversations.")
        with closing(store.connect()) as conn:
            initialize_session_schema(conn, store.db_path)
            if write:
                with indexed_write(conn, store.base_dir) as writer:
                    ensure_supported_version(conn, store.db_path)
                    yield conn, writer
            else:
                conn.execute("BEGIN")
                ensure_supported_version(conn, store.db_path)
                yield conn
    except (sqlite3.Error, OSError) as err:
        raise SnowError(
            "session_persist_failed" if write else "session_unavailable",
            "Could not save Buddy history." if write else "Could not read Buddy history.",
        ) from err


def _validate_turn_messages(messages: tuple[NeutralMessage, ...]) -> tuple[NeutralMessage, ...]:
    if len(messages) < 2 or messages[0].role != "user" or messages[-1].role != "assistant":
        raise SnowError("session_corrupt", "Invalid Buddy conversation.")
    return messages


def _group_buddy_messages(
    base_dir: Path,
    buddy_id: str,
    msg_rows: list[sqlite3.Row],
    turn_ids: list[int],
    expected_count: int,
) -> dict[int, tuple[NeutralMessage, ...]]:
    messages = read_buddy_messages(base_dir, buddy_id, msg_rows, start=0, count=expected_count)
    grouped: dict[int, list[NeutralMessage]] = {}
    for row, message in zip(msg_rows, messages, strict=True):
        grouped.setdefault(row["turn_id"], []).append(message)
    if set(grouped) != set(turn_ids):
        raise SnowError("session_corrupt", "Invalid Buddy conversation.")
    return {
        turn_id: _validate_turn_messages(tuple(grouped[turn_id]))
        for turn_id in turn_ids
    }


def read_buddy_turns(store: SessionStore, parent_id: str, key: str) -> list[BuddyTurn]:
    if not store.db_path.exists():
        return []
    with _connection(store) as conn:
        thread = conn.execute(
            "SELECT b.buddy_id, b.message_count AS buddy_count, s.message_count AS main_count"
            " FROM buddy_threads b JOIN sessions s USING(session_id)"
            " WHERE b.session_id=? AND b.name_key=?",
            (parent_id, key),
        ).fetchone()
        if thread is None:
            return []
        buddy_id = thread["buddy_id"]
        turn_rows = conn.execute(
            "SELECT id, main_count FROM buddy_turns WHERE buddy_id=? ORDER BY id",
            (buddy_id,),
        ).fetchall()
        if not turn_rows:
            if thread["buddy_count"] != 0:
                raise SnowError("session_corrupt", "Invalid Buddy message count.")
            return []
        msg_rows = conn.execute(
            "SELECT * FROM buddy_messages WHERE buddy_id=? ORDER BY msg_index",
            (buddy_id,),
        ).fetchall()
        by_turn = _group_buddy_messages(
            store.base_dir, buddy_id, msg_rows,
            [row["id"] for row in turn_rows], thread["buddy_count"],
        )
        turns = []
        for row in turn_rows:
            previous = turns[-1].main_count if turns else 0
            if row["main_count"] < previous or row["main_count"] > thread["main_count"]:
                raise SnowError("session_corrupt", "Invalid Buddy reference to main history.")
            turns.append(BuddyTurn(row["main_count"], by_turn[row["id"]]))
        return turns


def append_buddy_turn(
    store: SessionStore, parent_id: str, cwd: str, parent_model: str,
    parent_thinking: ThinkingChoice | None, *, name: str, turn: BuddyTurn,
    question: str | None, reply: str, model_id: str, thinking: ThinkingChoice | None,
) -> int:
    """Commit the private delta and its presentation together, including /ask before turn 1."""
    _validate_turn_messages(turn.messages)
    now = now_iso()
    with _connection(store, write=True) as (conn, writer):
        parent = conn.execute(
            "SELECT turn_count, message_count FROM sessions WHERE session_id=?", (parent_id,),
        ).fetchone()
        if parent is None:
            title = derive_session_title(question or turn.messages[0].display_text())
            conn.execute(
                "INSERT INTO sessions(session_id, seq, cwd, model_id, thinking_json,"
                " title, created_at, updated_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                (parent_id, next_seq(conn), cwd, parent_model, serialize_thinking(parent_thinking),
                 title or parent_id, now, now),
            )
        if turn.main_count > (parent["message_count"] if parent else 0):
            raise SnowError("session_persist_failed", "Buddy history is ahead of the saved chat.")
        key = name.casefold()
        conn.execute(
            "INSERT INTO buddy_threads(buddy_id, session_id, name, name_key) VALUES (?, ?, ?, ?)"
            " ON CONFLICT(session_id, name_key) DO NOTHING",
            (new_buddy_id(), parent_id, name, key),
        )
        thread = conn.execute(
            "SELECT buddy_id, message_count FROM buddy_threads WHERE session_id=? AND name_key=?",
            (parent_id, key),
        ).fetchone()
        buddy_id = thread["buddy_id"]
        message_count = int(thread["message_count"])
        max_msg = conn.execute(
            "SELECT MAX(msg_index) AS value FROM buddy_messages WHERE buddy_id=?", (buddy_id,),
        ).fetchone()["value"]
        if (max_msg if max_msg is not None else -1) != message_count - 1:
            raise SnowError("session_corrupt", "Buddy message counters do not match its index.")
        cursor = conn.execute(
            "INSERT INTO buddy_turns(buddy_id, main_count, after_turn, model_id, thinking_json,"
            " question, reply, created_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
            (buddy_id, turn.main_count, parent["turn_count"] if parent else 0, model_id,
             serialize_thinking(thinking), question, reply, now),
        )
        turn_id = cursor.lastrowid
        written = writer.append_buddy(
            buddy_id,
            message_count,
            ((turn_id, msg.role, now, serialize_message(msg)) for msg in turn.messages),
        )
        conn.execute(
            "UPDATE buddy_threads SET message_count=? WHERE buddy_id=?",
            (message_count + written, buddy_id),
        )
        return turn_id


def list_buddy_sessions(store: SessionStore, cwd: Path) -> list[dict]:
    if not store.db_path.exists():
        return []
    with _connection(store) as conn:
        rows = conn.execute(
            "SELECT b.session_id AS parent_id, b.buddy_id AS session_id, b.name, s.title,"
            " t.model_id, t.created_at AS updated_at, substr(t.reply,1,160) AS summary,"
            " (SELECT count(*) FROM buddy_turns WHERE buddy_id=b.buddy_id) AS turn_count"
            " FROM sessions s JOIN buddy_threads b USING(session_id) JOIN buddy_turns t"
            " ON t.id=(SELECT max(id) FROM buddy_turns WHERE buddy_id=b.buddy_id)"
            " WHERE s.cwd=? ORDER BY t.id", (str(cwd.resolve()),),
        )
        return [
            {**dict(row), "title": f"✦ {row['name']} · {row['title'] or row['parent_id']}"}
            for row in rows
        ]


def _thread(conn, buddy_id: str, cwd: Path):
    validate_buddy_id(buddy_id)
    row = conn.execute(
        "SELECT b.name, b.session_id, b.message_count, s.cwd, s.title FROM buddy_threads b"
        " JOIN sessions s USING(session_id) WHERE b.buddy_id=?", (buddy_id,),
    ).fetchone()
    if row is None:
        raise SnowError("session_not_found", "Buddy conversation no longer exists.")
    if row["cwd"] != str(cwd.resolve()):
        raise SnowError("session_cwd_mismatch", "Buddy conversation belongs to another workspace.")
    return row


def preview_buddy(store: SessionStore, cwd: Path, buddy_id: str) -> BuddyPreview:
    with _connection(store) as conn:
        thread = _thread(conn, buddy_id, cwd)
    parent = store.load_session(thread["session_id"], include_turns=True)
    turns = tuple(
        t for t in parent.turns if not t.buddy or t.buddy.buddy_id in (None, buddy_id)
    )
    latest = next((t.buddy for t in reversed(turns) if t.buddy and t.buddy.buddy_id), None)
    if latest is None:
        raise SnowError("session_not_found", "No completed Buddy replies.")
    return BuddyPreview(
        buddy_id, thread["name"], parent.session_id, parent.title or parent.session_id,
        latest.model_id, turns,
    )


def _fork_messages(
    original: tuple[NeutralMessage, ...], row: sqlite3.Row, name: str,
) -> tuple[NeutralMessage, ...]:
    """Keep the exchange, without turning automatic admission into a new instruction."""
    prompt = f"[Buddy {name} · historical automatic comment]"
    if row["question"] is not None:
        prompt = f"[Question to Buddy {name}]\n{row['question']}"
    return (
        neutral_user_message(prompt),
        *original[1:-1],
        NeutralMessage("assistant", (TextPart(f"[Buddy {name}]\n{row['reply']}"),)),
    )


def fork_buddy(store: SessionStore, cwd: Path, preview: BuddyPreview) -> str:
    """Copy a complete preview into a new, independent chat in one transaction."""
    target = new_session_id()
    now = now_iso()
    with _connection(store, write=True) as (conn, writer):
        source = _thread(conn, preview.buddy_id, cwd)
        if source["session_id"] != preview.parent_id:
            raise SnowError("session_not_found", "Buddy conversation no longer exists.")
        latest = next(
            turn.buddy for turn in reversed(preview.turns)
            if turn.buddy and turn.buddy.buddy_id == preview.buddy_id
        )
        events = {row["id"]: row for row in conn.execute(
            "SELECT * FROM buddy_turns WHERE buddy_id=? AND id<=? ORDER BY id",
            (preview.buddy_id, latest.event_id),
        )}
        msg_rows = conn.execute(
            "SELECT * FROM buddy_messages WHERE buddy_id=? AND turn_id<=? ORDER BY msg_index",
            (preview.buddy_id, latest.event_id),
        ).fetchall()
        max_turn_id = conn.execute(
            "SELECT MAX(id) FROM buddy_turns WHERE buddy_id=?", (preview.buddy_id,),
        ).fetchone()[0]
        if len(msg_rows) > source["message_count"] or (
            max_turn_id == latest.event_id and len(msg_rows) != source["message_count"]
        ):
            raise SnowError("session_corrupt", "Buddy message counters do not match its index.")
        by_turn = _group_buddy_messages(
            store.base_dir, preview.buddy_id, msg_rows, list(events), len(msg_rows),
        )
        last = events[latest.event_id]
        title = derive_session_title(f"Fork · {source['name']} · {preview.title}")
        conn.execute(
            "INSERT INTO sessions(session_id, seq, cwd, model_id, thinking_json, title,"
            " summary, turn_count, created_at, updated_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (target, next_seq(conn), source["cwd"], last["model_id"], last["thinking_json"],
             title, derive_session_summary(last["reply"], ()), len(preview.turns), now, now),
        )
        source_turn = 0
        batches = []
        presentations = {}
        for number, turn in enumerate(preview.turns, 1):
            buddy = turn.buddy
            if buddy:
                presentations[number] = {
                    "name": buddy.name, "question": buddy.question, "reply": buddy.reply,
                    "inline_position": buddy.inline_position,
                }
            if buddy and buddy.buddy_id:
                event = events[buddy.event_id]
                messages = _fork_messages(by_turn[buddy.event_id], event, source["name"])
                conn.execute(
                    "INSERT INTO session_turns(session_id, turn_no, model_id, thinking_json,"
                    " user_preview, reply_preview, tool_call_count, created_at)"
                    " VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                    (target, number, event["model_id"], event["thinking_json"],
                     derive_turn_preview(messages[0].display_text()),
                     derive_turn_preview(buddy.reply),
                     count_tool_calls(messages), event["created_at"]),
                )
            else:
                source_turn += 1
                messages = turn.messages
                conn.execute(
                    "INSERT INTO session_turns(session_id, turn_no, model_id, thinking_json,"
                    " user_preview, reply_preview, tool_call_count, files_json, created_at)"
                    " SELECT ?, ?, model_id, thinking_json, user_preview, reply_preview,"
                    " tool_call_count, files_json, created_at FROM session_turns"
                    " WHERE session_id=? AND turn_no=?",
                    (target, number, preview.parent_id, source_turn),
                )
                if turn.transcript is not None:
                    conn.execute(
                        "INSERT INTO session_turn_transcripts VALUES (?, ?, ?)",
                        (target, number, turn.transcript),
                    )
            batches.append((number, messages))
        writer.append(target, 0, (
            (number, m.role, now, serialize_message(m, include_metrics=False))
            for number, messages in batches for m in messages
        ))
        count = sum(len(messages) for _, messages in batches)
        conn.execute("UPDATE sessions SET message_count=? WHERE session_id=?", (count, target))
        conn.execute(
            "INSERT INTO session_forks VALUES (?, ?, ?, ?)",
            (target, preview.buddy_id, len(preview.turns),
             json.dumps(presentations, ensure_ascii=False)),
        )
    return target
