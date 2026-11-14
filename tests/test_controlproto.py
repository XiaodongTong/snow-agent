"""Baseline tests for the control record protocol parser."""

from __future__ import annotations

from snow_agent.core.controlproto import ControlRecordParser

CID = "0123456789abcdef0123456789abcdef"
OTHER_CID = "fedcba9876543210fedcba9876543210"


def record(cid: str, kind: str, value: str, newline: bool = True) -> bytes:
    text = f"__SNOW_CTL__/1 {cid} {kind} {value}"
    if newline:
        text += "\n"
    return text.encode("ascii")


def collect(parser: ControlRecordParser, *chunks: bytes) -> bytes:
    out = bytearray()
    for chunk in chunks:
        out += parser.feed(chunk)
    out += parser.finish()
    return bytes(out)


def test_normal_record_removed_and_collected() -> None:
    parser = ControlRecordParser(CID)
    cleaned = collect(parser, b"hello\n", record(CID, "exit", "0"))
    assert cleaned == b"hello\n"
    assert parser.records[0].kind == "exit"
    assert parser.records[0].value == "0"


def test_record_split_across_chunks() -> None:
    raw = b"biz\n" + record(CID, "exit", "7")
    for split in range(1, len(raw)):
        parser = ControlRecordParser(CID)
        cleaned = collect(parser, raw[:split], raw[split:])
        assert cleaned == b"biz\n", f"split at {split}"
        assert parser.records[0].value == "7", f"split at {split}"


def test_marker_split_across_chunks() -> None:
    parser = ControlRecordParser(CID)
    cleaned = collect(parser, b"biz\n__SNO", b"W_CTL__/1 " + CID.encode() + b" exit 0\n")
    assert cleaned == b"biz\n"
    assert parser.records[0].value == "0"


def test_final_record_without_trailing_newline() -> None:
    parser = ControlRecordParser(CID)
    cleaned = collect(parser, b"biz\n", record(CID, "exit", "0", newline=False))
    assert cleaned == b"biz\n"
    assert parser.records[0].value == "0"


def test_prep_record_and_exit_255() -> None:
    parser = ControlRecordParser(CID)
    cleaned = collect(parser, record(CID, "prep", "cwd"), record(CID, "exit", "255"))
    assert cleaned == b""
    assert [(rec.kind, rec.value) for rec in parser.records] == [("prep", "cwd"), ("exit", "255")]


def test_similar_text_with_other_correlation_id_is_kept() -> None:
    parser = ControlRecordParser(CID)
    alien = record(OTHER_CID, "exit", "0")
    cleaned = collect(parser, b"before\n", alien, b"after\n")
    assert cleaned == b"before\n" + alien + b"after\n"
    assert parser.records == []


def test_glued_record_after_unterminated_business_output() -> None:
    parser = ControlRecordParser(CID)
    cleaned = collect(parser, b"no-trailing-newline", record(CID, "exit", "5"))
    assert cleaned == b"no-trailing-newline"
    assert parser.records[0].value == "5"


def test_invalid_payload_is_business_output() -> None:
    parser = ControlRecordParser(CID)
    junk = b"__SNOW_CTL__/1 " + CID.encode() + b" bogus payload\n"
    cleaned = collect(parser, junk)
    assert cleaned == junk
    assert parser.records == []


def test_exit_value_above_255_is_business_output() -> None:
    parser = ControlRecordParser(CID)
    junk = b"__SNOW_CTL__/1 " + CID.encode() + b" exit 999\n"
    cleaned = collect(parser, junk)
    assert cleaned == junk
    assert parser.records == []


def test_binary_and_multiline_business_bytes_survive() -> None:
    parser = ControlRecordParser(CID)
    raw = bytes(range(256)) + b"\nmore\n" + record(CID, "exit", "1")
    cleaned = collect(parser, raw)
    assert cleaned == bytes(range(256)) + b"\nmore\n"
    assert parser.records[0].value == "1"


def test_empty_and_incremental_feeds() -> None:
    parser = ControlRecordParser(CID)
    out = parser.feed(b"")
    out += parser.feed(b"a" * 20)  # no marker overlap: released immediately
    out += parser.feed(b"b" * 20)
    out += parser.finish()
    assert out == b"a" * 20 + b"b" * 20  # nothing lost or duplicated


def test_short_business_line_is_released_immediately() -> None:
    """Business output shorter than the marker must not wait for finish()."""
    parser = ControlRecordParser(CID)
    out = parser.feed(b"e1\n")
    assert out == b"e1\n"
    assert parser.finish() == b""


def test_short_chunks_assembling_a_marker_are_still_stripped() -> None:
    """A marker fed one byte at a time is held, then removed; no early leaks.

    Business bytes before the marker leave immediately even at one byte per
    feed, which is what the overlap-based retention guarantees.
    """
    raw = b"biz\n" + record(CID, "exit", "0")
    parser = ControlRecordParser(CID)
    out = bytearray()
    for index in range(len(raw)):
        out += parser.feed(raw[index : index + 1])
        assert b"__SNOW_CTL__" not in bytes(out)
    out += parser.finish()
    assert bytes(out) == b"biz\n"
    assert parser.records[0].value == "0"


def test_business_suffix_that_resembles_marker_prefix_is_held_then_released() -> None:
    """b'e__' overlaps MARKER's first bytes: held, then released as business."""
    parser = ControlRecordParser(CID)
    assert parser.feed(b"e__") == b"e"  # "__" may start a marker: held
    assert parser.feed(b"x\n") == b"__x\n"  # overlap ruled out: released
    assert parser.finish() == b""
    assert parser.records == []


def test_marker_split_after_business_prefix_is_stripped() -> None:
    parser = ControlRecordParser(CID)
    out = parser.feed(b"e1__SNO")  # b"e1" leaves, b"__SNO" held
    assert out == b"e1"
    out += parser.feed(b"W_CTL__/1 " + CID.encode() + b" exit 3\n")
    assert out == b"e1"
    assert parser.records[0].value == "3"
    assert parser.finish() == b""
