"""Target-side control record protocol (version 1).

The remote wrapper reports preparation failures and the target exit code on
stderr using single-line records::

    __SNOW_CTL__/1 <32-hex correlation id> <prep cwd|prep exec|exit <0-255>>

Records always end with a newline, but business stderr may lack a trailing
newline, so the parser treats the marker as an in-stream boundary and also
handles records glued to unterminated business output. The correlation id
keeps records from other or past executions out of the cleanup; it reduces
collisions, it is not a security boundary against a hostile remote.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

RECORD_VERSION = 1
MARKER = f"__SNOW_CTL__/{RECORD_VERSION}".encode("ascii")
PREP_STAGES = ("cwd", "exec")

# One full record line without its trailing newline.
_RECORD_RE = re.compile(
    rb"__SNOW_CTL__/1 ([0-9a-f]{32}) (prep (?:cwd|exec)|exit (?:[0-9]{1,3}))$"
)


@dataclass(frozen=True)
class ControlRecord:
    """One accepted control record."""

    kind: str  # "prep" or "exit"
    value: str  # prep stage token ("cwd"/"exec") or decimal exit code


def _marker_overlap(buffer: bytearray | bytes) -> int:
    """Longest suffix of ``buffer`` that is a proper prefix of :data:`MARKER`.

    A marker spanning a feed boundary has its in-buffer part as exactly such
    an overlap, so retaining only this many bytes never delays business text
    (overlap 0) while never losing a split marker.
    """
    max_check = min(len(MARKER) - 1, len(buffer))
    for k in range(max_check, 0, -1):
        if bytes(buffer[-k:]) == MARKER[:k]:
            return k
    return 0


class ControlRecordParser:
    """Incrementally removes matching control records from a stderr byte stream.

    Feed stderr chunks as they arrive; each :meth:`feed` call returns business
    bytes that are safe to emit immediately. At end of stream call
    :meth:`finish`, which also honours a final record without trailing newline.
    """

    def __init__(self, correlation_id: str) -> None:
        self._cid = correlation_id.encode("ascii")
        self._buffer = bytearray()
        self.records: list[ControlRecord] = []

    def feed(self, chunk: bytes) -> bytes:
        """Consume one chunk and return the business bytes safe to emit now."""
        self._buffer.extend(chunk)
        out = bytearray()
        while True:
            idx = self._buffer.find(MARKER)
            if idx < 0:
                # Retain only the suffix that could be the first bytes of a
                # marker split across feeds; plain business text overlaps in
                # zero positions and is released immediately.
                keep = _marker_overlap(self._buffer)
                if keep:
                    out += self._buffer[:-keep]
                    del self._buffer[:-keep]
                else:
                    out += self._buffer
                    self._buffer.clear()
                break
            nl = self._buffer.find(b"\n", idx)
            if nl < 0:
                # Hold everything from the marker: it may still become a record.
                out += self._buffer[:idx]
                del self._buffer[:idx]
                break
            # Business bytes before the marker are always business output.
            out += self._buffer[:idx]
            line = bytes(self._buffer[idx : nl + 1])
            record = self._match(line[:-1])
            if record is not None:
                self.records.append(record)
            else:
                out += line
            del self._buffer[: nl + 1]
        return bytes(out)

    def finish(self) -> bytes:
        """Flush at end of stream; returns the remaining business bytes."""
        out = bytes(self._buffer)
        if out.startswith(MARKER):
            record = self._match(out)
            if record is not None:
                self.records.append(record)
                out = b""
        self._buffer.clear()
        return out

    def _match(self, line: bytes) -> ControlRecord | None:
        match = _RECORD_RE.fullmatch(line)
        if match is None or match.group(1) != self._cid:
            return None
        kind_bytes, _, value_bytes = match.group(2).partition(b" ")
        kind = kind_bytes.decode("ascii")
        value = value_bytes.decode("ascii")
        if kind == "exit" and int(value) > 255:
            return None
        return ControlRecord(kind=kind, value=value)
