"""Durable, one-line-per-message history with a transactional SQLite index.

The index is the commit boundary. Append under BEGIN IMMEDIATE and sync the
bytes before committing. Readers never consume an unindexed tail. A writer
repairs a tail left by a process crash before appending the next batch.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import BinaryIO

from .agent_session_codec import (
    PAYLOAD_VERSION,
    deserialize_message,
    validate_buddy_id,
    validate_session_id,
)
from .errors import SnowError
from .model_messages import NeutralMessage


def history_path(base: Path, session_id: str) -> Path:
    return base / "sessions" / f"{validate_session_id(session_id)}.jsonl"


def buddy_history_path(base: Path, buddy_id: str) -> Path:
    return base / "sessions" / f"{validate_buddy_id(buddy_id)}.jsonl"


def _corrupt(sid: str) -> SnowError:
    key = "buddy_id" if sid.startswith("b-") else "session_id"
    return SnowError(
        "session_corrupt", "Session JSONL is missing, damaged or inconsistent with its index.",
        details={key: sid},
        next_steps=("Restore the session file and database from a matching backup.",),
    )


def _sync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def indexed_write(conn: sqlite3.Connection, base: Path) -> Iterator[HistoryWriter]:
    """Undo ordinary I/O or SQL failures while still holding the writer lock."""
    conn.execute("BEGIN IMMEDIATE")
    writer = HistoryWriter(conn, base)
    try:
        yield writer
        conn.commit()
    except BaseException:
        if conn.in_transaction:
            writer.undo()
            conn.rollback()
        raise


class HistoryWriter:
    def __init__(self, conn: sqlite3.Connection, base: Path) -> None:
        self.conn = conn
        self.base = base
        self.original_sizes: dict[Path, int] = {}

    def undo(self) -> None:
        for path, size in self.original_sizes.items():
            with suppress(OSError):
                if size:
                    with open(path, "r+b", opener=_open_existing) as file:
                        file.truncate(size)
                else:
                    path.unlink()

    def append(
        self, sid: str, start: int, records: Iterable[tuple[int, str, str, str]],
    ) -> int:
        """Append (turn_no, role, created_at, serialized message) in message order."""
        path = history_path(self.base, sid)
        last = self.conn.execute(
            "SELECT msg_index, byte_offset, byte_length, checksum FROM session_messages"
            " WHERE session_id=? ORDER BY msg_index DESC LIMIT 1", (sid,),
        ).fetchone()
        return self._append_stream(
            path, sid, last, start, records,
            "INSERT INTO session_messages(session_id, turn_no, msg_index, role,"
            " payload_version, created_at, byte_offset, byte_length, checksum)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
        )

    def append_buddy(
        self, buddy_id: str, start: int, records: Iterable[tuple[int, str, str, str]],
    ) -> int:
        """Append (turn_id, role, created_at, serialized message) in message order."""
        path = buddy_history_path(self.base, buddy_id)
        last = self.conn.execute(
            "SELECT msg_index, byte_offset, byte_length, checksum FROM buddy_messages"
            " WHERE buddy_id=? ORDER BY msg_index DESC LIMIT 1", (buddy_id,),
        ).fetchone()
        return self._append_stream(
            path, buddy_id, last, start, records,
            "INSERT INTO buddy_messages(buddy_id, turn_id, msg_index, role,"
            " payload_version, created_at, byte_offset, byte_length, checksum)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
        )

    def _append_stream(
        self,
        path: Path,
        owner_id: str,
        last: sqlite3.Row | None,
        start: int,
        records: Iterable[tuple[int, str, str, str]],
        insert_sql: str,
    ) -> int:
        if (last["msg_index"] + 1 if last else 0) != start:
            raise _corrupt(owner_id)
        written = 0
        with _open_append(path, owner_id, last) as (file, offset, size):
            # After a crash during migration a file may exist before any
            # index row does. Only reuse a byte-for-byte prefix of our input.
            existing = size if not start else 0
            self.original_sizes.setdefault(path, existing or offset)
            for index, (turn, role, created, raw) in enumerate(records, start):
                line = (raw + "\n").encode("utf-8")
                common = min(len(line), max(0, existing - offset))
                if common and file.read(common) != line[:common]:
                    raise _corrupt(owner_id)
                if common < len(line):
                    file.write(line[common:])
                self.conn.execute(
                    insert_sql,
                    (owner_id, turn, index, role, PAYLOAD_VERSION, created, offset, len(line),
                     hashlib.sha256(line).digest()),
                )
                offset += len(line)
                written += 1
            if existing > offset:
                raise _corrupt(owner_id)
            file.flush()
            os.fsync(file.fileno())
        if not start:
            _sync_directory(path.parent)
        return written


@contextmanager
def _open_append(
    path: Path, sid: str, last: sqlite3.Row | None,
) -> Iterator[tuple[BinaryIO, int, int]]:
    """Verify the last committed record before discarding any unindexed tail."""
    if last is None and not path.parent.exists():
        path.parent.mkdir(mode=0o700)
        _sync_directory(path.parent.parent)
    if path.parent.is_symlink():
        raise _corrupt(sid)
    flags = os.O_RDWR | os.O_NOFOLLOW
    try:
        fd = os.open(path, flags if last else flags | os.O_CREAT, 0o600)
    except FileNotFoundError as err:
        raise _corrupt(sid) from err
    with os.fdopen(fd, "r+b") as file:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise _corrupt(sid)
        if stat.S_IMODE(info.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
        offset = 0
        if last:
            position, length = last["byte_offset"], last["byte_length"]
            offset = position + length
            if position < 0 or length <= 0 or info.st_size < offset:
                raise _corrupt(sid)
            file.seek(position)
            if hashlib.sha256(file.read(length)).digest() != last["checksum"]:
                raise _corrupt(sid)
            if info.st_size > offset:
                file.truncate(offset)
                file.seek(offset)
        yield file, offset, info.st_size


def _open_existing(path: str, flags: int) -> int:
    return os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)


def read_messages(
    base: Path, sid: str, rows: list[sqlite3.Row], *, start: int, count: int,
) -> tuple[NeutralMessage, ...]:
    """Read only the selected contiguous index range, in chronological order."""
    return _read_messages_at(history_path(base, sid), sid, rows, start=start, count=count)


def read_buddy_messages(
    base: Path, buddy_id: str, rows: list[sqlite3.Row], *, start: int, count: int,
) -> tuple[NeutralMessage, ...]:
    """Read a contiguous Buddy message range from its indexed JSONL file."""
    return _read_messages_at(
        buddy_history_path(base, buddy_id), buddy_id, rows, start=start, count=count,
    )


def _read_messages_at(
    path: Path, owner_id: str, rows: list[sqlite3.Row], *, start: int, count: int,
) -> tuple[NeutralMessage, ...]:
    if len(rows) != count:
        raise _corrupt(owner_id)
    messages = []
    for row, raw in _indexed_lines_at(path, owner_id, rows, start=start, count=count):
        message = deserialize_message(raw, payload_version=row["payload_version"])
        if message.role != row["role"]:
            raise _corrupt(owner_id)
        messages.append(message)
    return tuple(messages)


def indexed_lines(
    base: Path, sid: str, rows: Iterable[sqlite3.Row], *, start: int, count: int,
) -> Iterator[tuple[sqlite3.Row, str]]:
    """Stream the exact stored records without decoding or re-encoding their JSON."""
    yield from _indexed_lines_at(history_path(base, sid), sid, rows, start=start, count=count)


def _indexed_lines_at(
    path: Path, owner_id: str, rows: Iterable[sqlite3.Row], *, start: int, count: int,
) -> Iterator[tuple[sqlite3.Row, str]]:
    if not count:
        return
    seen = 0
    try:
        if path.parent.is_symlink():
            raise _corrupt(owner_id)
        with open(path, "rb", opener=_open_existing) as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise _corrupt(owner_id)
            size = info.st_size
            for index, row in enumerate(rows, start):
                if start and index == start:
                    file.seek(row["byte_offset"])
                length = row["byte_length"]
                if (
                    row["msg_index"] != index or row["byte_offset"] != file.tell()
                    or not 0 < length <= size - file.tell()
                ):
                    raise _corrupt(owner_id)
                line = file.read(length)
                if not line.endswith(b"\n") or hashlib.sha256(line).digest() != row["checksum"]:
                    raise _corrupt(owner_id)
                seen += 1
                yield row, line[:-1].decode("utf-8")
            if seen != count:
                raise _corrupt(owner_id)
    except (OSError, ValueError, TypeError, OverflowError) as err:
        raise _corrupt(owner_id) from err


def migrate_messages(conn: sqlite3.Connection, writer: HistoryWriter) -> None:
    """Stream legacy payloads in index order without loading the whole database."""
    for sid, count in conn.execute("SELECT session_id, message_count FROM sessions"):
        if not count:
            continue
        rows = conn.execute(
            "SELECT * FROM legacy_session_messages WHERE session_id=? ORDER BY msg_index", (sid,),
        )
        writer.append(sid, 0, _legacy_records(sid, rows, count))
    if conn.execute("SELECT COUNT(*) FROM legacy_session_messages").fetchone()[0] != (
        conn.execute("SELECT COUNT(*) FROM session_messages").fetchone()[0]
    ):
        raise SnowError("session_corrupt", "The original session message count is inconsistent.")
    conn.execute("DROP TABLE legacy_session_messages")


def _legacy_records(sid: str, rows: sqlite3.Cursor, count: int):
    seen = 0
    for row in rows:
        raw = row["payload_json"]
        msg = deserialize_message(raw, payload_version=row["payload_version"])
        if seen != row["msg_index"] or msg.role != row["role"]:
            raise _corrupt(sid)
        if "\n" in raw or "\r" in raw:
            raw = json.dumps(json.loads(raw), ensure_ascii=False, separators=(",", ":"))
        yield row["turn_no"], msg.role, row["created_at"], raw
        seen += 1
    if seen != count:
        raise _corrupt(sid)


def migrate_buddy_messages(conn: sqlite3.Connection, writer: HistoryWriter) -> None:
    """Export legacy buddy_turns.messages_json into per-Buddy JSONL files and SQLite index."""
    conn.execute(
        "INSERT INTO buddy_turns("
        " id, buddy_id, main_count, after_turn, inline_position,"
        " model_id, thinking_json, question, reply, created_at)"
        " SELECT id, buddy_id, main_count, after_turn, inline_position,"
        " model_id, thinking_json, question, reply, created_at"
        " FROM legacy_buddy_turns ORDER BY id"
    )
    expected = 0
    buddy_ids = [row["buddy_id"] for row in conn.execute("SELECT buddy_id FROM buddy_threads")]
    for buddy_id in buddy_ids:
        turns = conn.execute(
            "SELECT id, messages_json, created_at FROM legacy_buddy_turns"
            " WHERE buddy_id=? ORDER BY id",
            (buddy_id,),
        ).fetchall()
        if not turns:
            conn.execute("UPDATE buddy_threads SET message_count=0 WHERE buddy_id=?", (buddy_id,))
            continue
        count = writer.append_buddy(buddy_id, 0, _legacy_buddy_records(buddy_id, turns))
        conn.execute(
            "UPDATE buddy_threads SET message_count=? WHERE buddy_id=?", (count, buddy_id),
        )
        expected += count
    if (
        conn.execute("SELECT COUNT(*) FROM legacy_buddy_turns").fetchone()[0]
        != conn.execute("SELECT COUNT(*) FROM buddy_turns").fetchone()[0]
        or conn.execute("SELECT COUNT(*) FROM buddy_messages").fetchone()[0] != expected
    ):
        raise SnowError("session_corrupt", "The original Buddy message count is inconsistent.")
    conn.execute("DROP TABLE legacy_buddy_turns")


def _legacy_buddy_records(buddy_id: str, rows: list[sqlite3.Row]):
    for row in rows:
        try:
            raw_list = json.loads(row["messages_json"])
        except (TypeError, ValueError) as err:
            raise _corrupt(buddy_id) from err
        if not isinstance(raw_list, list) or len(raw_list) < 2:
            raise _corrupt(buddy_id)
        first_role = None
        last_role = None
        for pos, raw in enumerate(raw_list):
            if not isinstance(raw, str):
                raise _corrupt(buddy_id)
            msg = deserialize_message(raw)
            if pos == 0:
                first_role = msg.role
            last_role = msg.role
            if "\n" in raw or "\r" in raw:
                raw = json.dumps(json.loads(raw), ensure_ascii=False, separators=(",", ":"))
            yield row["id"], msg.role, row["created_at"], raw
        if first_role != "user" or last_role != "assistant":
            raise _corrupt(buddy_id)
