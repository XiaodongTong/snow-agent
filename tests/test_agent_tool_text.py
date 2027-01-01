"""Unit tests for the model-facing text of the built-in agent's tool results.

The session stores every tool result as its envelope. When a request is
encoded the six workspace tools' and WebFetch's envelopes become the plain
text other agents use - one path per line, ``Found N matches``,
``<line>: <content>``, ``Exit code: N``, a fetched page as it was read - and
a failure is its message. Nothing persisted changes shape, and other tools
keep their stored content.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from snow_agent.core.agent_shell import BASH_SCHEMA, RunBashLimits
from snow_agent.core.agent_tool_text import (
    MAX_TOOL_TEXT_BYTES,
    TEXT_TOOLS,
    bound_tool_text,
    tool_result_failed,
    tool_result_text,
)

_TRUNCATED = (
    "(Results are truncated: showing first {count} results.)"
)


def stored(result: dict[str, Any]) -> str:
    return json.dumps(result)


def text(name: str, data: dict[str, Any], **envelope: Any) -> str:
    return tool_result_text(name, stored({"ok": True, "data": data, **envelope}))


def test_the_rendered_tools_are_the_six_workspace_tools_and_webfetch() -> None:
    assert TEXT_TOOLS == {"Glob", "Grep", "Read", "Write", "Edit", "Bash", "WebFetch"}


def test_glob() -> None:
    assert text("Glob", {"paths": ["src/a.ts", "src/b.ts"], "truncated": False}) == (
        "src/a.ts\nsrc/b.ts"
    )
    assert text("Glob", {"paths": [], "truncated": False}) == "No files found"
    # an empty listing says why when the pattern named a missing directory
    assert (
        text("Glob", {"paths": [], "truncated": False, "note": "Directory 'x' does not exist."})
        == "No files found (Directory 'x' does not exist)"
    )
    paths = [f"src/f{index}.ts" for index in range(200)]
    assert text("Glob", {"paths": paths, "truncated": True}) == "\n".join(
        paths + ["", _TRUNCATED.format(count=200)]
    )


def test_grep() -> None:
    assert text(
        "Grep",
        {
            "matches": [
                {"path": "src/a.py", "line": 3, "text": "delay = 1"},
                {"path": "src/a.py", "line": 9, "text": "delay = 2"},
                {"path": "src/b.py", "line": 1, "text": "delay = 3"},
            ],
            "files": [],
            "truncated": False,
        },
    ) == (
        "Found 3 matches\n"
        "src/a.py:\n"
        "  Line 3: delay = 1\n"
        "  Line 9: delay = 2\n"
        "src/b.py:\n"
        "  Line 1: delay = 3"
    )
    assert text("Grep", {"matches": [], "files": [], "truncated": False}) == "No matches found"
    assert (
        text("Grep", {"matches": [], "files": ["src/a.py"], "truncated": False})
        == "Found 1 file\nsrc/a.py"
    )
    assert text(
        "Grep",
        {
            "matches": [],
            "files": ["src/a.py", "src/b.py"],
            "truncated": True,
            "note": "Stopped at the 200-file limit.",
        },
    ) == (
        "Search may be incomplete. Stopped at the 200-file limit.\n"
        "Found 2 files\nsrc/a.py\nsrc/b.py"
    )


def test_legacy_grep_reports_scan_limits_with_and_without_matches() -> None:
    original = {
        "files": [], "truncated": True, "note": "File 'large.txt' was not fully scanned.",
    }
    for matches in ([], [{"path": "small.txt", "line": 1, "text": "hit"}]):
        rendered = text("Grep", {**original, "matches": matches})
        assert "Search may be incomplete" in rendered
        assert original["note"] in rendered
    assert text("Grep", {**original, "matches": []}).endswith(
        "No matches in the searched portion."
    )


def test_glob_renders_timeout_when_no_paths_were_found() -> None:
    assert text("Glob", {
        "paths": [], "truncated": True, "search_complete": False, "timed_out": True,
        "note": "Search timed out after 30 seconds.",
    }) == "Search incomplete. Search timed out after 30 seconds."


def test_read() -> None:
    lines = [{"line": 1, "text": "a = 1"}, {"line": 2, "text": "b = 2"}]
    assert (
        text(
            "Read",
            {
                "path": "src/a.py",
                "start_line": 1,
                "lines": lines,
                "truncated": False,
                "total_lines": 2,
            },
        )
        == "Read file src/a.py, lines 1-2 of 2\n1: a = 1\n2: b = 2"
    )
    # a page that leaves the file continuing names where to go on
    page = {
        "path": "src/a.py",
        "start_line": 5,
        "lines": [{"line": 5, "text": "a = 1"}],
        "truncated": True,
        "next": 6,
        "note": "File continues beyond the returned window.",
    }
    assert text("Read", page) == (
        "Read file src/a.py, lines 5-5\n5: a = 1\n"
        "[Output truncated. Continue reading with offset: 6]"
    )
    assert text(
        "Read",
        {
            "path": "src/a.py",
            "start_line": 1,
            "lines": lines[:1],
            "truncated": True,
            "next": 2,
            "note": "A line longer than a page was cut; the rest of it is skipped.",
        },
    ) == (
        "Read file src/a.py, lines 1-1\n1: a = 1\n"
        "[Output truncated. Continue reading with offset: 2]\n"
        "(A line longer than a page was cut; the rest of it is skipped)"
    )
    assert (
        text(
            "Read",
            {
                "path": "src/a.py",
                "start_line": 900,
                "lines": [],
                "truncated": False,
                "note": "Offset 900 is past the end of the file (40 lines).",
            },
        )
        == "Read file src/a.py, 0 lines\n(Offset 900 is past the end of the file (40 lines))"
    )


def test_write_and_edit() -> None:
    assert text("Write", {"path": "x/y/z.txt", "bytes": 1, "change": "created"}) == (
        "Created file x/y/z.txt"
    )
    assert (
        text(
            "Write",
            {"path": "x/y/z.txt", "bytes": 1, "change": "created", "parent_created": True},
        )
        == "Created file x/y/z.txt (its directory was created too)"
    )
    assert text("Write", {"path": "z.txt", "bytes": 1, "change": "modified"}) == (
        "Wrote file z.txt"
    )
    assert (
        text("Edit", {"path": "z.txt", "bytes": 1, "change": "modified", "replacements": 1})
        == "Edited z.txt (1 replacement)"
    )
    assert (
        text("Edit", {"path": "z.txt", "bytes": 1, "change": "modified", "replacements": 3})
        == "Edited z.txt (3 replacements)"
    )


def test_bash() -> None:
    for schema in (BASH_SCHEMA, RunBashLimits.from_env().schema()):
        description = schema["description"]
        assert "Foreground results omit exit code 0" in description
        assert "nonzero codes as 'Exit code: N'" in description
        assert "background handoff has no final exit code yet" in description

    done = {"exit_code": 0, "stdout": "out\n", "stderr": "", "timed_out": False, "truncated": False}
    assert text("Bash", done) == "out\n"
    assert text("Bash", {**done, "stdout": "", "stderr": "err\n"}) == "[stderr]\nerr\n"
    assert text("Bash", {**done, "stdout": "", "stderr": ""}) == "(no output)"
    assert text("Bash", {**done, "exit_code": 3, "stderr": "bad\n"}) == (
        "out\n[stderr]\nbad\nExit code: 3"
    )
    assert text("Bash", {**done, "exit_code": -15, "stdout": ""}) == (
        "(no output)\nExit code: -15 (killed by signal 15)"
    )
    assert text("Bash", {**done, "timed_out": True, "stdout": ""}) == (
        "(no output)\nCommand timed out and was terminated."
    )
    # a handed-off command says so and that its result will arrive on its own
    handed = {**done, "backgrounded": True, "command_id": "bg-2", "stdout": "start\n"}
    del handed["exit_code"]
    assert text("Bash", handed) == (
        "Command moved to the background (command ID: bg-2). It keeps running and you"
        " will be notified with its final result.\nstart\n"
    )
    # only a note about lost output is kept; the other notes (hand-off,
    # timeout, exit code) repeat the lines above
    clipped = {
        **done,
        "backgrounded": True,
        "command_id": "bg-3",
        "stdout": "x" * 1000,
        "truncated": True,
        "note": (
            "Command bg-3 exceeded the 1s foreground wait and is continuing in the"
            " background (24h hard limit). Output above is what was captured so far;"
            " there is no final exit_code yet. You will be notified automatically"
            " with the final result when it finishes. Do not poll or re-run this"
            " command. stdout exceeded the 262144-byte stream buffer; 999 middle"
            " bytes were skipped."
        ),
    }
    del clipped["exit_code"]
    rendered = text("Bash", clipped)
    assert rendered.startswith("Command moved to the background (command ID: bg-3).")
    assert rendered.endswith(
        "x" * 1000
        + "\n(stdout exceeded the 262144-byte stream buffer; 999 middle bytes were skipped)"
    )


def test_a_failure_is_its_message() -> None:
    failure = stored({"ok": False, "error": {"code": "not_found", "message": "No such file."}})
    assert tool_result_text("Read", failure) == "No such file."
    assert tool_result_failed(failure) is True
    assert tool_result_failed(stored({"ok": True, "data": {}})) is False
    assert tool_result_failed("plain text") is False


def test_the_envelope_note_is_the_last_line() -> None:
    """What the argument normalisation changed and which keys were ignored."""
    result = tool_result_text(
        "Read",
        stored(
            {
                "ok": True,
                "data": {"path": "a.md", "start_line": 1, "lines": [], "truncated": False},
                "note": "Parameter 'path' was applied as 'file_path'.",
            }
        ),
    )
    assert result == ("Read file a.md, 0 lines\n(Parameter 'path' was applied as 'file_path'.)")
    failure = tool_result_text(
        "Read",
        stored(
            {
                "ok": False,
                "error": {"code": "not_found", "message": "File not found: 'a.md'."},
                "note": "Ignored unexpected parameter(s) 'line_numbers'.",
            }
        ),
    )
    assert failure == ("File not found: 'a.md'.\n(Ignored unexpected parameter(s) 'line_numbers'.)")


def test_webfetch_is_the_page_as_it_was_read() -> None:
    """The body is not wrapped in a JSON envelope: a page that is itself JSON
    keeps its quotes and newlines instead of arriving escaped."""
    page = '{"name": "snow",\n  "path": "C:\\\\tmp"}'
    fetched = {
        "url": "https://example.test/data.json",
        "title": None,
        "text": page,
        "truncated": False,
    }
    assert text("WebFetch", fetched) == (
        "Fetched https://example.test/data.json\n" + page
    )


def test_webfetch_names_where_the_page_came_from() -> None:
    """The URL is the final one after redirects; a title written across
    lines stays one line."""
    page = {
        "url": "https://example.test/guide/",
        "title": "  Release\n   notes  ",
        "content_type": "text/html",
        "text": "# Release notes\n\n- Fixed a crash",
        "truncated": False,
    }
    assert text("WebFetch", page) == (
        "Fetched https://example.test/guide/ (title: Release notes)\n"
        "# Release notes\n\n- Fixed a crash"
    )


def test_webfetch_truncation_and_empty_pages_say_so() -> None:
    # A page that could not be saved is only cut, and its note says so.
    cut = {
        "url": "https://example.test/big",
        "title": None,
        "text": "x" * 10,
        "truncated": True,
        "note": "Content truncated at the 48 KiB text limit.",
    }
    assert text("WebFetch", cut) == (
        "Fetched https://example.test/big\n"
        + "x" * 10
        + "\n(Content truncated at the 48 KiB text limit)"
    )
    nothing = {
        "url": "https://example.test/empty",
        "title": None,
        "text": "",
        "truncated": False,
        "note": "The server returned no content (HTTP 204).",
    }
    assert text("WebFetch", nothing) == (
        "Fetched https://example.test/empty\n(The server returned no content (HTTP 204))"
    )
    shell = {
        "url": "https://example.test/app",
        "title": "App",
        "text": "",
        "truncated": False,
    }
    assert text("WebFetch", shell) == (
        "Fetched https://example.test/app (title: App)\n(no content)"
    )


def test_webfetch_cut_page_ends_with_the_saved_file_and_the_line_to_continue_at() -> None:
    saved = "/Users/me/.snow-agent/web-fetch/20261213T101530Z-ab12cd34.txt"
    paged = {
        "url": "https://example.test/big",
        "title": "Big",
        "text": "first\nsecond\n",
        "truncated": True,
        "saved_path": saved,
        "next": 3,
    }
    assert text("WebFetch", paged) == (
        "Fetched https://example.test/big (title: Big)\nfirst\nsecond\n"
        f'[Output truncated. The full content was saved to: "{saved}".'
        " Continue reading with the Read tool at offset: 3]"
    )
    # Cut inside one long line, there is no line to continue at; notes follow
    # the marker, and a page that does not end in a newline gets one before it.
    single = {
        "url": "https://example.test/big",
        "title": None,
        "text": "x" * 10,
        "truncated": True,
        "saved_path": saved,
        "note": "The page stops inside line 1.",
    }
    assert text("WebFetch", single) == (
        "Fetched https://example.test/big\n"
        + "x" * 10
        + f'\n[Output truncated. The full content was saved to: "{saved}"]'
        + "\n(The page stops inside line 1)"
    )


def test_webfetch_failure_is_its_message() -> None:
    failure = stored(
        {
            "ok": False,
            "error": {
                "code": "http_error",
                "message": "The server returned HTTP 404 for https://example.test/gone.",
                "status_code": 404,
            },
        }
    )
    assert tool_result_text("WebFetch", failure) == (
        "The server returned HTTP 404 for https://example.test/gone."
    )
    assert tool_result_failed(failure) is True


def test_other_tools_and_raw_text_stay_as_stored() -> None:
    searched = {"ok": True, "data": {"query": "snow", "results": []}}
    assert tool_result_text("WebSearch", stored(searched)) == stored(searched)
    assert tool_result_text("Bash", "plain output") == "plain output"
    assert tool_result_text("Bash", "[1, 2]") == "[1, 2]"
    # a result that was clipped before it was stored is shown as it is
    assert tool_result_text("Bash", stored({"ok": True, "data": "clipped"})) == "clipped"


def test_bound_tool_text_cuts_at_a_line_end() -> None:
    small = "line\n" * 10
    assert bound_tool_text(small, limit=100) == small
    lines = [f"{index:06d}" for index in range(10_000)]
    cut = bound_tool_text("\n".join(lines), limit=MAX_TOOL_TEXT_BYTES)
    assert len(cut.encode("utf-8")) <= MAX_TOOL_TEXT_BYTES
    assert cut.endswith("\n[Output truncated]")
    kept = cut[: -len("\n[Output truncated]")].split("\n")
    assert kept == lines[: len(kept)]  # whole lines only, in order
    # a single line with no end in sight is cut anywhere, on a character boundary
    wide = "雪" * 40_000
    cut = bound_tool_text(wide, limit=100)
    assert len(cut.encode("utf-8")) <= 100
    assert cut.endswith("[Output truncated]") and cut.startswith("雪雪")


@pytest.mark.parametrize("name", sorted(TEXT_TOOLS))
def test_an_empty_result_still_renders(name: str) -> None:
    assert isinstance(text(name, {}), str)
