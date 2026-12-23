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

from .agent_session_codec import PAYLOAD_VERSION, deserialize_message, validate_session_id
from .errors import SnowError
from .model_messages import NeutralMessage


def history_path(base: Path, session_id: str) -> Path:
    return base / "sessions" / f"{validate_session_id(session_id)}.jsonl"


def _corrupt(sid: str) -> SnowError:
    return SnowError(
        "session_corrupt", "Session JSONL is missing, damaged or inconsistent with its index.",
        details={"session_id": sid},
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
    ) -> None:
        """Append (turn_no, role, created_at, serialized message) in message order."""
        path = history_path(self.base, sid)
        last = self.conn.execute(
            "SELECT msg_index, byte_offset, byte_length, checksum FROM session_messages"
            " WHERE session_id=? ORDER BY msg_index DESC LIMIT 1", (sid,),
        ).fetchone()
        if (last["msg_index"] + 1 if last else 0) != start:
            raise _corrupt(sid)
        with _open_append(path, sid, last) as (file, offset, size):
            # After a crash during migration a file may exist before any
            # index row does. Only reuse a byte-for-byte prefix of our input.
            existing = size if not start else 0
            self.original_sizes.setdefault(path, existing or offset)
            for index, (turn, role, created, raw) in enumerate(records, start):
                line = (raw + "\n").encode("utf-8")
                common = min(len(line), max(0, existing - offset))
                if common and file.read(common) != line[:common]:
                    raise _corrupt(sid)
                if common < len(line):
                    file.write(line[common:])
                self.conn.execute(
                    "INSERT INTO session_messages(session_id, turn_no, msg_index, role,"
                    " payload_version, created_at, byte_offset, byte_length, checksum)"
                    " VALUES(?,?,?,?,?,?,?,?,?)",
                    (sid, turn, index, role, PAYLOAD_VERSION, created, offset, len(line),
                     hashlib.sha256(line).digest()),
                )
                offset += len(line)
            if existing > offset:
                raise _corrupt(sid)
            file.flush()
            os.fsync(file.fileno())
        if not start:
            _sync_directory(path.parent)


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
    if len(rows) != count:
        raise _corrupt(sid)
    messages = []
    for row, raw in indexed_lines(base, sid, rows, start=start, count=count):
        message = deserialize_message(raw, payload_version=row["payload_version"])
        if message.role != row["role"]:
            raise _corrupt(sid)
        messages.append(message)
    return tuple(messages)


def indexed_lines(
    base: Path, sid: str, rows: Iterable[sqlite3.Row], *, start: int, count: int,
) -> Iterator[tuple[sqlite3.Row, str]]:
    """Stream the exact stored records without decoding or re-encoding their JSON."""
    if not count:
        return
    path = history_path(base, sid)
    seen = 0
    try:
        if path.parent.is_symlink():
            raise _corrupt(sid)
        with open(path, "rb", opener=_open_existing) as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise _corrupt(sid)
            size = info.st_size
            for index, row in enumerate(rows, start):
                if start and index == start:
                    file.seek(row["byte_offset"])
                length = row["byte_length"]
                if (
                    row["msg_index"] != index or row["byte_offset"] != file.tell()
                    or not 0 < length <= size - file.tell()
                ):
                    raise _corrupt(sid)
                line = file.read(length)
                if not line.endswith(b"\n") or hashlib.sha256(line).digest() != row["checksum"]:
                    raise _corrupt(sid)
                seen += 1
                yield row, line[:-1].decode("utf-8")
            if seen != count:
                raise _corrupt(sid)
    except (OSError, ValueError, TypeError, OverflowError) as err:
        raise _corrupt(sid) from err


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
