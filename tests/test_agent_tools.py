"""Unit tests for the built-in agent workspace tools.

Covers the six tool happy paths (Glob / Grep / Read / Write / Edit / Bash;
Bash process behavior lives in ``test_agent_shell.py``), ordinary filesystem
path semantics (absolute paths, ``..`` escapes, symlink following, traversal
loop protection, special files), direct access to ``.env`` / ``.git/``
entries and key files like any other file while file discovery skips hidden
entries, truncation caps on Glob / Grep / Read, Grep regex and literal
semantics and its output modes, Read paging, Write create-or-replace with
parent creation, Edit unique and replace-all replacement, the changed-files
ledger, parameter validation and the workspace-root guard. The agent loop
phases built on top of this module rely on the exact result envelopes and
error codes pinned here.
"""

from __future__ import annotations

import logging
import os
import stat as stat_module
import time
from pathlib import Path
from typing import Any

import pytest

from snow_agent.core import agent_edit, agent_tools
from snow_agent.core.agent_loop import LoopLimits
from snow_agent.core.agent_models import ModelEntry
from snow_agent.core.agent_search import listing_bytes, match_bytes
from snow_agent.core.agent_shell import (
    MAX_BASH_COMMAND_CHARS,
    MAX_BASH_TIMEOUT_SECONDS,
    MIN_BASH_TIMEOUT_SECONDS,
)
from snow_agent.core.agent_tool_results import result_json, serialized_bytes
from snow_agent.core.agent_tool_text import MAX_TOOL_TEXT_BYTES, tool_result_text
from snow_agent.core.agent_tools import (
    MAX_GLOB_ENTRIES,
    MAX_READ_LINES,
    MAX_WRITE_BYTES,
    FileChange,
    WorkspaceTools,
)
from snow_agent.core.errors import SnowError
from snow_agent.core.model_adapter import OpenAIModelAdapter
from snow_agent.core.model_messages import ToolCall


@pytest.fixture()
def workspace(tmp_path: Path) -> Path:
    """A small workspace with notes, plain files, .env files and .git/."""
    root = tmp_path / "ws"
    (root / "notes").mkdir(parents=True)
    (root / "nested" / "deep").mkdir(parents=True)
    (root / "notes" / "a.md").write_text(
        "first line\ndelay api gateway to friday\nthird\n", encoding="utf-8"
    )
    (root / "notes" / "b.md").write_text("delay docs review to monday\n", encoding="utf-8")
    (root / "unrelated.txt").write_text("nothing to delay here\n", encoding="utf-8")
    (root / "nested" / "deep" / "c.txt").write_text("deep file\n", encoding="utf-8")
    (root / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (root / "secrets.env").write_text("SECRET=2\n", encoding="utf-8")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    return root


def make_tools(root: Path) -> WorkspaceTools:
    return WorkspaceTools(root)


def ok(result: dict[str, Any]) -> dict[str, Any]:
    assert result["ok"] is True, result
    return result["data"]


def err(result: dict[str, Any], code: str) -> str:
    assert result["ok"] is False, result
    assert result["error"]["code"] == code, result
    return result["error"]["message"]


# ---- schemas ---------------------------------------------------------------------


def test_schemas_shape(workspace: Path) -> None:
    schemas = make_tools(workspace).schemas()
    assert [schema["name"] for schema in schemas] == [
        "Glob",
        "Grep",
        "Read",
        "Write",
        "Edit",
        "Bash",
    ]
    for schema in schemas:
        assert schema["type"] == "function"
        assert schema["description"]
        params = schema["parameters"]
        assert params["type"] == "object"
        assert params["additionalProperties"] is False
        assert isinstance(params["required"], list)
    glob_props = schemas[0]["parameters"]["properties"]
    assert list(glob_props) == ["pattern", "path", "hidden"]
    assert glob_props["hidden"]["type"] == "boolean"
    assert schemas[0]["parameters"]["required"] == ["pattern"]
    # the directory a pattern is relative to is optional on both search tools
    grep_props = schemas[1]["parameters"]["properties"]
    assert list(grep_props) == [
        "pattern",
        "path",
        "glob",
        "ignore_case",
        "output_mode",
        "literal",
    ]
    assert grep_props["output_mode"]["enum"] == ["content", "files_with_matches"]
    assert schemas[1]["parameters"]["required"] == ["pattern"]
    read_props = schemas[2]["parameters"]["properties"]
    assert list(read_props) == ["file_path", "offset", "limit"]
    assert read_props["offset"]["minimum"] == 1
    assert read_props["limit"]["maximum"] == MAX_READ_LINES
    assert schemas[2]["parameters"]["required"] == ["file_path"]
    write_props = schemas[3]["parameters"]["properties"]
    assert write_props["content"]["maxLength"] == MAX_WRITE_BYTES
    edit_props = schemas[4]["parameters"]["properties"]
    assert list(edit_props) == ["file_path", "old_string", "new_string", "replace_all"]
    assert edit_props["old_string"]["minLength"] == 1
    assert edit_props["new_string"]["minLength"] == 0
    assert schemas[4]["parameters"]["required"] == ["file_path", "old_string", "new_string"]
    bash_props = schemas[5]["parameters"]["properties"]
    assert list(bash_props) == ["command", "workdir", "timeout", "background"]
    assert bash_props["timeout"]["minimum"] == MIN_BASH_TIMEOUT_SECONDS
    assert bash_props["timeout"]["maximum"] == MAX_BASH_TIMEOUT_SECONDS
    assert bash_props["command"]["maxLength"] == MAX_BASH_COMMAND_CHARS
    assert schemas[5]["parameters"]["required"] == ["command"]
    # copies are fresh so callers cannot corrupt the shared definitions
    schemas[0]["name"] = "mutated"
    assert make_tools(workspace).schemas()[0]["name"] == "Glob"


# ---- Glob happy paths --------------------------------------------------------------


def test_glob_happy_paths_and_sorting(workspace: Path) -> None:
    tools = make_tools(workspace)
    data = ok(tools.execute("Glob", {"pattern": "*.md"}))
    assert data == {"paths": [], "truncated": False}
    data = ok(tools.execute("Glob", {"pattern": "notes/*.md"}))
    assert data == {"paths": ["notes/a.md", "notes/b.md"], "truncated": False}
    data = ok(tools.execute("Glob", {"pattern": "**/*.txt"}))
    assert data["paths"] == ["nested/deep/c.txt", "unrelated.txt"]
    assert data["truncated"] is False


def test_glob_recursive_double_star_and_question_mark(workspace: Path) -> None:
    tools = make_tools(workspace)
    # '**' also matches zero segments, so '**/*.md' includes root-level files
    (workspace / "top.md").write_text("top\n", encoding="utf-8")
    data = ok(tools.execute("Glob", {"pattern": "**/*.md"}))
    assert data["paths"] == ["notes/a.md", "notes/b.md", "top.md"]
    data = ok(tools.execute("Glob", {"pattern": "notes/?.md"}))
    assert data["paths"] == ["notes/a.md", "notes/b.md"]
    data = ok(tools.execute("Glob", {"pattern": "notes/**/a.md"}))
    assert data["paths"] == ["notes/a.md"]


def test_glob_path_scopes_the_search(workspace: Path) -> None:
    """``path`` is the directory ``pattern`` is relative to."""
    tools = make_tools(workspace)
    data = ok(tools.execute("Glob", {"pattern": "**/*.md", "path": "notes"}))
    assert data["paths"] == ["notes/a.md", "notes/b.md"]
    data = ok(tools.execute("Glob", {"pattern": "*.md", "path": "nested"}))
    assert data["paths"] == []
    # an absolute ``path``; results inside the workspace stay workspace-relative
    data = ok(tools.execute("Glob", {"pattern": "**/*.txt", "path": str(workspace / "nested")}))
    assert data["paths"] == ["nested/deep/c.txt"]
    # outside the workspace the results are absolute, as for any other path
    (workspace.parent / "outside.txt").write_text("outside\n", encoding="utf-8")
    data = ok(tools.execute("Glob", {"pattern": "*.txt", "path": str(workspace.parent)}))
    assert [os.path.basename(path) for path in data["paths"]] == ["outside.txt"]
    assert all(os.path.isabs(path) for path in data["paths"])
    # a directory the pattern names that is missing matches nothing, and the
    # result says why instead of looking merely empty
    data = ok(tools.execute("Glob", {"pattern": "missing/**/*.md"}))
    assert data == {
        "paths": [],
        "truncated": False,
        "note": "Directory 'missing' does not exist.",
    }
    data = ok(tools.execute("Glob", {"pattern": "notes/a.md/*.md"}))
    assert data["note"] == "'notes/a.md' is not a directory."
    # a missing ``path`` is an error: the call asked for that directory
    err(tools.execute("Glob", {"pattern": "**/*.md", "path": "missing"}), "not_found")
    err(tools.execute("Glob", {"pattern": "**/*.md", "path": "notes/a.md"}), "not_a_directory")
    err(tools.execute("Glob", {"pattern": "*.md", "path": "a\x00b"}), "invalid_params")


def test_glob_brace_and_character_class(workspace: Path) -> None:
    tools = make_tools(workspace)
    data = ok(tools.execute("Glob", {"pattern": "notes/*.{md,txt}"}))
    assert data["paths"] == ["notes/a.md", "notes/b.md"]
    data = ok(tools.execute("Glob", {"pattern": "notes/[ab].md"}))
    assert data["paths"] == ["notes/a.md", "notes/b.md"]
    data = ok(tools.execute("Glob", {"pattern": "notes/[!a].md"}))
    assert data["paths"] == ["notes/b.md"]


def test_glob_pattern_names_a_hidden_entry(workspace: Path) -> None:
    """A pattern that names a dot entry lists dot entries; ``.git`` stays out."""
    (workspace / ".config").mkdir()
    (workspace / ".config" / "app.ini").write_text("[a]\n", encoding="utf-8")
    (workspace / ".gitignore").write_text("notes/b.md\n", encoding="utf-8")
    tools = make_tools(workspace)
    data = ok(tools.execute("Glob", {"pattern": ".env"}))
    assert data["paths"] == [".env"]
    data = ok(tools.execute("Glob", {"pattern": ".config/*.ini"}))
    assert data["paths"] == [".config/app.ini"]
    data = ok(tools.execute("Glob", {"pattern": "**/.gitignore"}))
    assert data["paths"] == [".gitignore"]
    data = ok(tools.execute("Glob", {"pattern": ".git/*"}))
    assert data["paths"] == []


def test_glob_respects_gitignore(workspace: Path) -> None:
    (workspace / ".gitignore").write_text("*.log\nbuild/\n!keep.log\n", encoding="utf-8")
    (workspace / "notes" / "trace.log").write_text("x\n", encoding="utf-8")
    (workspace / "build").mkdir()
    (workspace / "build" / "out.txt").write_text("x\n", encoding="utf-8")
    (workspace / "keep.log").write_text("x\n", encoding="utf-8")
    tools = make_tools(workspace)
    data = ok(tools.execute("Glob", {"pattern": "**/*"}))
    assert "notes/trace.log" not in data["paths"]
    assert "build/out.txt" not in data["paths"]
    assert "keep.log" in data["paths"]


def test_glob_pattern_keeps_ordinary_path_semantics_under_a_path(workspace: Path) -> None:
    """An absolute pattern keeps its own location; '..' climbs out of ``path``."""
    tools = make_tools(workspace)
    data = ok(
        tools.execute(
            "Glob", {"pattern": str(workspace / "notes" / "*.md"), "path": "nested"}
        )
    )
    assert data["paths"] == ["notes/a.md", "notes/b.md"]
    data = ok(tools.execute("Glob", {"pattern": "../**/*.txt", "path": "notes"}))
    assert data["paths"] == ["nested/deep/c.txt", "unrelated.txt"]


# ---- Grep happy paths --------------------------------------------------------------


def test_grep_happy_path(workspace: Path) -> None:
    tools = make_tools(workspace)
    data = ok(tools.execute("Grep", {"pattern": "delay", "glob": "**/*.md"}))
    assert data["truncated"] is False
    assert data["matches"] == [
        {"path": "notes/a.md", "line": 2, "text": "delay api gateway to friday"},
        {"path": "notes/b.md", "line": 1, "text": "delay docs review to monday"},
    ]


def test_grep_single_file_direct_mode(workspace: Path) -> None:
    """``path`` naming a file searches that file alone."""
    tools = make_tools(workspace)
    data = ok(tools.execute("Grep", {"pattern": "delay", "path": "notes/a.md"}))
    assert data["matches"] == [
        {"path": "notes/a.md", "line": 2, "text": "delay api gateway to friday"}
    ]
    assert data["files"] == []
    data = ok(tools.execute("Grep", {"pattern": "absent", "path": "notes/a.md"}))
    assert data["matches"] == []


def test_grep_options(workspace: Path) -> None:
    """Case, output mode and a file filter that matches at any depth."""
    (workspace / "notes" / "c.txt").write_text("Delay again\n", encoding="utf-8")
    tools = make_tools(workspace)
    data = ok(tools.execute("Grep", {"pattern": "delay"}))
    assert [match["path"] for match in data["matches"]] == [
        "notes/a.md",
        "notes/b.md",
        "unrelated.txt",
    ]
    data = ok(tools.execute("Grep", {"pattern": "DELAY", "ignore_case": True}))
    assert len(data["matches"]) == 4
    # a filter without a slash applies at any depth
    data = ok(tools.execute("Grep", {"pattern": "delay", "glob": "*.md"}))
    assert [match["path"] for match in data["matches"]] == ["notes/a.md", "notes/b.md"]
    data = ok(tools.execute("Grep", {"pattern": "delay", "glob": "notes/*"}))
    assert [match["path"] for match in data["matches"]] == ["notes/a.md", "notes/b.md"]
    # the files-only mode returns paths without line numbers
    data = ok(tools.execute("Grep", {"pattern": "delay", "output_mode": "files_with_matches"}))
    assert data["files"] == ["notes/a.md", "notes/b.md", "unrelated.txt"]
    assert data["matches"] == []
    assert data["truncated"] is False


def test_grep_skips_ignored_and_hidden_git_entries(workspace: Path) -> None:
    (workspace / "notes" / "ignored.md").write_text("delay ignored\n", encoding="utf-8")
    (workspace / ".gitignore").write_text("ignored.md\n", encoding="utf-8")
    (workspace / ".git" / "hidden.md").write_text("delay hidden\n", encoding="utf-8")
    tools = make_tools(workspace)
    data = ok(tools.execute("Grep", {"pattern": "delay"}))
    assert "notes/ignored.md" not in [match["path"] for match in data["matches"]]
    # hidden files are searched when they are not inside .git
    data = ok(tools.execute("Grep", {"pattern": "SECRET", "glob": "**/*"}))
    assert {match["path"] for match in data["matches"]} == {".env", "secrets.env"}
    assert ok(tools.execute("Grep", {"pattern": "delay", "path": ".git"}))["matches"] == []


def test_grep_path_scopes_the_search(workspace: Path) -> None:
    """``path`` is where the search starts, for a directory and for one file."""
    tools = make_tools(workspace)
    data = ok(tools.execute("Grep", {"pattern": "delay", "glob": "**/*.md", "path": "notes"}))
    assert [match["path"] for match in data["matches"]] == ["notes/a.md", "notes/b.md"]
    data = ok(tools.execute("Grep", {"pattern": "nothing", "glob": "**/*", "path": "notes"}))
    assert data["matches"] == []
    data = ok(tools.execute("Grep", {"pattern": "delay", "glob": "a.md", "path": "notes"}))
    assert data["matches"] == [
        {"path": "notes/a.md", "line": 2, "text": "delay api gateway to friday"}
    ]
    data = ok(tools.execute("Grep", {"pattern": "delay", "path": "notes/a.md", "glob": "*.md"}))
    assert [match["path"] for match in data["matches"]] == ["notes/a.md"]
    err(
        tools.execute("Grep", {"pattern": "delay", "glob": "a.md", "path": "missing"}),
        "not_found",
    )
    message = err(
        tools.execute("Grep", {"pattern": "delay", "glob": "a.md", "path": "notes/a.md/x"}),
        "not_a_directory",
    )
    assert "notes/a.md" in message
    err(
        tools.execute("Grep", {"pattern": "delay", "glob": "a.md", "path": "a\x00b"}),
        "invalid_params",
    )


def test_grep_regex_by_default_and_literal_on_request(workspace: Path) -> None:
    (workspace / "regex.md").write_text(
        "has a.*b literally\nhas axxxb too\nplain\n", encoding="utf-8"
    )
    tools = make_tools(workspace)
    data = ok(tools.execute("Grep", {"pattern": "a.*b", "path": "regex.md"}))
    assert [m["line"] for m in data["matches"]] == [1, 2]
    data = ok(tools.execute("Grep", {"pattern": "a.*b", "path": "regex.md", "literal": True}))
    assert [m["line"] for m in data["matches"]] == [1]


def test_grep_regex_mode_matches_per_line(workspace: Path) -> None:
    tools = make_tools(workspace)
    data = ok(tools.execute("Grep", {"pattern": r"d\w+ay \w+", "glob": "**/*.md"}))
    assert [(m["path"], m["line"]) for m in data["matches"]] == [
        ("notes/a.md", 2),
        ("notes/b.md", 1),
    ]
    data = ok(tools.execute("Grep", {"pattern": "^first", "path": "notes/a.md"}))
    assert [m["line"] for m in data["matches"]] == [1]
    data = ok(tools.execute("Grep", {"pattern": r"x{2,}", "glob": "**/*.md"}))
    assert data["matches"] == []


def test_grep_invalid_regex_fails_explicitly(workspace: Path) -> None:
    """Text that is not a valid expression fails with the way out named."""
    tools = make_tools(workspace)
    message = err(tools.execute("Grep", {"pattern": "delay(", "glob": "**/*.md"}), "invalid_regex")
    assert "delay(" in message
    message = err(tools.execute(
                            "Grep",
                            {
                                "pattern": "[unclosed",
                                "path": "notes/a.md",
                            }), "invalid_regex")
    assert "literal" in message
    # literal mode accepts the same text unchanged
    data = ok(tools.execute("Grep", {"pattern": "delay(", "glob": "**/*.md", "literal": True}))
    assert data["matches"] == []


def test_grep_skips_non_utf8_files(workspace: Path) -> None:
    (workspace / "blob.bin").write_bytes(b"\xff\xfe\x00 delay nowhere \x89png")
    tools = make_tools(workspace)
    data = ok(tools.execute("Grep", {"pattern": "delay", "glob": "**/*"}))
    assert all(match["path"] != "blob.bin" for match in data["matches"])
    # a file named outright that is not text is an error, not a silent skip
    message = err(tools.execute("Grep", {"pattern": "delay", "path": "blob.bin"}), "not_utf8")
    assert "blob.bin" in message


# ---- Read happy paths --------------------------------------------------------------


def test_read_happy_path_and_defaults(workspace: Path) -> None:
    tools = make_tools(workspace)
    data = ok(tools.execute("Read", {"file_path": "notes/a.md"}))
    assert data == {
        "path": "notes/a.md",
        "start_line": 1,
        "lines": [
            {"line": 1, "text": "first line"},
            {"line": 2, "text": "delay api gateway to friday"},
            {"line": 3, "text": "third"},
        ],
        "truncated": False,
        "total_lines": 3,
    }
    windowed = ok(
        tools.execute("Read", {"file_path": "notes/a.md", "offset": 2, "limit": 1})
    )
    assert windowed["lines"] == [{"line": 2, "text": "delay api gateway to friday"}]
    assert windowed["start_line"] == 2
    assert windowed["truncated"] is True
    assert windowed["next"] == 3
    assert windowed["note"] == "File continues beyond the returned window."


def test_read_window_at_eof_is_not_truncated(workspace: Path) -> None:
    tools = make_tools(workspace)
    data = ok(tools.execute("Read", {"file_path": "notes/a.md", "offset": 3, "limit": 5}))
    assert data["lines"] == [{"line": 3, "text": "third"}]
    assert data["truncated"] is False
    exact = ok(tools.execute("Read", {"file_path": "notes/a.md", "limit": 3}))
    assert len(exact["lines"]) == 3
    assert exact["truncated"] is False


def test_read_start_line_beyond_eof(workspace: Path) -> None:
    """An offset past the end is an empty page that says how long the file is."""
    tools = make_tools(workspace)
    data = ok(tools.execute("Read", {"file_path": "notes/a.md", "offset": 100}))
    assert data["lines"] == []
    assert data["truncated"] is False
    assert data["note"] == "Offset 100 is past the end of the file (3 lines)."


def test_read_rejects_directory_and_non_utf8(workspace: Path) -> None:
    tools = make_tools(workspace)
    message = err(tools.execute("Read", {"file_path": "notes"}), "not_regular_file")
    assert "directory" in message and "Glob" in message
    (workspace / "latin.txt").write_bytes(b"caf\xe9 latin-1\n")
    err(tools.execute("Read", {"file_path": "latin.txt"}), "not_utf8")


def test_missing_file_names_similar_ones(workspace: Path) -> None:
    """The not-found error offers the closest existing names."""
    tools = make_tools(workspace)
    message = err(tools.execute("Read", {"file_path": "unrelated.md"}), "not_found")
    assert message == "File not found: 'unrelated.md'. Did you mean: unrelated.txt?"
    # the same name in another letter case counts first (a case-sensitive
    # filesystem resolves such a Read, so the lookup is checked directly)
    assert tools._similar_names(workspace / "notes" / "A.MD") == ["notes/a.md"]
    message = err(
        tools.execute("Edit", {"file_path": "notes/b.xmd", "old_string": "a", "new_string": "b"}),
        "not_found",
    )
    assert message == (
        "File not found: 'notes/b.xmd'. Did you mean: notes/b.md, notes/a.md?"
    )
    message = err(tools.execute("Read", {"file_path": "zzz/qqq/zzz.txt"}), "not_found")
    assert message == "File not found: 'zzz/qqq/zzz.txt'."


def test_read_path_normalization_keeps_target_inside(workspace: Path) -> None:
    tools = make_tools(workspace)
    data = ok(tools.execute("Read", {"file_path": "notes/../notes/a.md"}))
    assert data["path"] == "notes/a.md"
    assert data["lines"][0]["text"] == "first line"


# ---- Write happy paths ---------------------------------------------------------------


def test_write_create_and_overwrite_changes(workspace: Path) -> None:
    tools = make_tools(workspace)
    data = ok(tools.execute("Write", {"file_path": "notes/summary.md", "content": "hello\n"}))
    assert data == {"path": "notes/summary.md", "bytes": 6, "change": "created"}
    assert (workspace / "notes" / "summary.md").read_text(encoding="utf-8") == "hello\n"
    data = ok(tools.execute("Write", {"file_path": "notes/a.md", "content": "replaced\n"}))
    assert data == {"path": "notes/a.md", "bytes": 9, "change": "modified"}
    assert (workspace / "notes" / "a.md").read_text(encoding="utf-8") == "replaced\n"
    # created-then-modified stays created; first-change order is kept
    ok(tools.execute("Write", {"file_path": "notes/summary.md", "content": "again\n"}))
    assert tools.changed_files() == (
        FileChange("notes/summary.md", "created"),
        FileChange("notes/a.md", "modified"),
    )
    data = ok(tools.execute("Write", {"file_path": "out_new.md", "content": ""}))
    assert data["bytes"] == 0 and data["change"] == "created"
    assert tools.changed_files()[-1] == FileChange("out_new.md", "created")


@pytest.mark.skipif(os.name != "posix", reason="POSIX file creation masks")
@pytest.mark.parametrize(("mask", "mode"), [(0o022, 0o644), (0o027, 0o640), (0o077, 0o600)])
def test_write_new_file_respects_umask(workspace: Path, mask: int, mode: int) -> None:
    tools = make_tools(workspace)
    previous = os.umask(mask)
    try:
        ok(tools.execute("Write", {"file_path": "new.sh", "content": "echo hi\n"}))
    finally:
        os.umask(previous)
    assert stat_module.S_IMODE((workspace / "new.sh").stat().st_mode) == mode


def test_write_overwrite_preserves_permissions(workspace: Path) -> None:
    target = workspace / "notes" / "a.md"
    target.chmod(0o640)
    tools = make_tools(workspace)
    data = ok(tools.execute("Write", {"file_path": "notes/a.md", "content": "new text\n"}))
    assert data["change"] == "modified"
    assert stat_module.S_IMODE(target.stat().st_mode) == 0o640


def test_write_rejects_directory_target(workspace: Path) -> None:
    tools = make_tools(workspace)
    message = err(tools.execute(
                            "Write",
                            {
                                "file_path": "notes",
                                "content": "x",
                            }), "not_regular_file")
    assert "regular file" in message
    assert tools.changed_files() == ()


def test_write_creates_missing_parents(workspace: Path) -> None:
    tools = make_tools(workspace)
    data = ok(tools.execute("Write", {"file_path": "missing/deep/new.md", "content": "x"}))
    assert data == {
        "path": "missing/deep/new.md",
        "bytes": 1,
        "change": "created",
        "parent_created": True,
    }
    assert (workspace / "missing" / "deep" / "new.md").read_text(encoding="utf-8") == "x"
    assert tools.changed_files() == (FileChange("missing/deep/new.md", "created"),)
    # an existing parent adds nothing to the result
    data = ok(tools.execute("Write", {"file_path": "missing/deep/next.md", "content": "x"}))
    assert "parent_created" not in data
    # a file in the way of a parent component is still an error
    err(tools.execute(
                  "Write",
                  {
                      "file_path": "notes/a.md/child.md",
                      "content": "x",
                  }), "not_a_directory")
    err(
        tools.execute("Write", {"file_path": "missing/deep/new.md/child.md", "content": "x"}),
        "not_a_directory",
    )


def test_write_content_too_large_leaves_nothing(workspace: Path) -> None:
    tools = make_tools(workspace)
    before = sorted(p.name for p in (workspace / "notes").iterdir())
    oversized = "雪" * 90_000  # 90k chars pass the schema, 270k bytes do not
    err(
        tools.execute("Write", {"file_path": "notes/big.md", "content": oversized}),
        "content_too_large",
    )
    assert not (workspace / "notes" / "big.md").exists()
    assert sorted(p.name for p in (workspace / "notes").iterdir()) == before
    assert tools.changed_files() == ()


def test_write_boundary_size_ok(workspace: Path) -> None:
    tools = make_tools(workspace)
    data = ok(tools.execute(
                        "Write",
                        {
                            "file_path": "boundary.md",
                            "content": "x" * MAX_WRITE_BYTES,
                        }))
    assert data["bytes"] == MAX_WRITE_BYTES


def test_write_failure_cleans_temp_file(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_replace(src: object, dst: object) -> None:
        raise OSError("simulated mid-write failure")

    monkeypatch.setattr(os, "replace", fail_replace)
    tools = make_tools(workspace)
    err(tools.execute("Write", {"file_path": "notes/broken.md", "content": "data"}), "io_error")
    assert not (workspace / "notes" / "broken.md").exists()
    assert not list((workspace / "notes").glob(".snow-write-*"))
    assert tools.changed_files() == ()


# ---- Edit ------------------------------------------------------------------------


def test_edit_replaces_unique_match(workspace: Path) -> None:
    tools = make_tools(workspace)
    data = ok(
        tools.execute(
            "Edit",
            {
                "file_path": "notes/a.md",
                "old_string": "delay api gateway to friday",
                "new_string": "delay api gateway to thursday\nextra",
            },
        )
    )
    expected = "first line\ndelay api gateway to thursday\nextra\nthird\n"
    assert data == {
        "path": "notes/a.md",
        "bytes": len(expected.encode("utf-8")),
        "change": "modified",
        "replacements": 1,
    }
    assert (workspace / "notes" / "a.md").read_text(encoding="utf-8") == expected
    assert tools.changed_files() == (FileChange("notes/a.md", "modified"),)


def test_edit_delete_with_empty_new_text(workspace: Path) -> None:
    tools = make_tools(workspace)
    ok(
        tools.execute(
            "Edit",
            {
                "file_path": "notes/b.md",
                "old_string": "delay docs review to monday\n",
                "new_string": "",
            },
        )
    )
    assert (workspace / "notes" / "b.md").read_bytes() == b""


def test_edit_zero_matches_leaves_file_untouched(workspace: Path) -> None:
    tools = make_tools(workspace)
    raw = (workspace / "notes" / "a.md").read_bytes()
    message = err(
        tools.execute(
            "Edit",
            {
                "file_path": "notes/a.md",
                "old_string": "gateway to tuesday",
                "new_string": "x",
            },
        ),
        "old_string_not_found",
    )
    assert "0 matches" in message
    assert (workspace / "notes" / "a.md").read_bytes() == raw
    assert tools.changed_files() == ()


def test_edit_multiple_matches_rejected(workspace: Path) -> None:
    (workspace / "dup.txt").write_text("same\nmiddle\nsame\n", encoding="utf-8")
    tools = make_tools(workspace)
    raw = (workspace / "dup.txt").read_bytes()
    message = err(
        tools.execute(
                  "Edit",
                  {
                      "file_path": "dup.txt",
                      "old_string": "same",
                      "new_string": "other",
                  }),
        "old_string_not_unique",
    )
    assert "2 times" in message
    assert "replace_all" in message
    assert (workspace / "dup.txt").read_bytes() == raw
    assert tools.changed_files() == ()
    # replace_all rewrites every occurrence and says how many
    data = ok(
        tools.execute(
            "Edit",
            {
                "file_path": "dup.txt",
                "old_string": "same",
                "new_string": "other",
                "replace_all": True,
            },
        )
    )
    assert data["replacements"] == 2
    assert (workspace / "dup.txt").read_text(encoding="utf-8") == "other\nmiddle\nother\n"


def test_edit_identical_strings_change_nothing(workspace: Path) -> None:
    tools = make_tools(workspace)
    raw = (workspace / "notes" / "a.md").read_bytes()
    message = err(
        tools.execute(
            "Edit", {"file_path": "notes/a.md", "old_string": "third", "new_string": "third"}
        ),
        "no_change",
    )
    assert "identical" in message
    assert (workspace / "notes" / "a.md").read_bytes() == raw
    assert tools.changed_files() == ()


def test_edit_zero_match_on_crlf_file_explains_line_endings(workspace: Path) -> None:
    """Read hides \\r, so the 0-match error on a CRLF file names the cause."""
    (workspace / "crlf.txt").write_bytes(b"alpha\r\nbeta\r\n")
    tools = make_tools(workspace)
    message = err(
        tools.execute(
            "Edit", {"file_path": "crlf.txt", "old_string": "alpha\nbeta", "new_string": "x"}
        ),
        "old_string_not_found",
    )
    assert "CRLF" in message
    assert (workspace / "crlf.txt").read_bytes() == b"alpha\r\nbeta\r\n"
    assert tools.changed_files() == ()
    # the LF-file message carries no CRLF hint
    message = err(
        tools.execute(
            "Edit",
            {"file_path": "notes/a.md", "old_string": "gateway to tuesday", "new_string": "x"},
        ),
        "old_string_not_found",
    )
    assert "CRLF" not in message


def test_edit_preserves_permissions(workspace: Path) -> None:
    target = workspace / "notes" / "b.md"
    target.chmod(0o604)
    tools = make_tools(workspace)
    ok(
        tools.execute(
            "Edit", {"file_path": "notes/b.md", "old_string": "monday", "new_string": "tuesday"}
        )
    )
    assert stat_module.S_IMODE(target.stat().st_mode) == 0o604


def test_edit_rejects_directory_non_utf8_and_oversized(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = make_tools(workspace)
    err(
        tools.execute("Edit", {"file_path": "notes", "old_string": "a", "new_string": "b"}),
        "not_regular_file",
    )
    (workspace / "latin.txt").write_bytes(b"caf\xe9 latin-1\n")
    err(
        tools.execute("Edit", {"file_path": "latin.txt", "old_string": "a", "new_string": "b"}),
        "not_utf8",
    )
    monkeypatch.setattr(agent_edit, "MAX_EDIT_FILE_BYTES", 4)
    err(
        tools.execute(
                  "Edit",
                  {
                      "file_path": "notes/a.md",
                      "old_string": "first",
                      "new_string": "x",
                  }),
        "content_too_large",
    )
    err(
        tools.execute("Edit", {"file_path": "absent.md", "old_string": "a", "new_string": "b"}),
        "not_found",
    )
    assert tools.changed_files() == ()


def test_write_and_edit_follow_in_workspace_symlink(workspace: Path) -> None:
    os.symlink(workspace / "notes" / "a.md", workspace / "inlink.md")
    tools = make_tools(workspace)
    data = ok(tools.execute("Write", {"file_path": "inlink.md", "content": "via link\n"}))
    assert data["change"] == "modified"
    assert (workspace / "notes" / "a.md").read_text(encoding="utf-8") == "via link\n"
    ok(
        tools.execute(
            "Edit",
            {
                "file_path": "inlink.md",
                "old_string": "via link",
                "new_string": "edited link",
            },
        )
    )
    assert (workspace / "notes" / "a.md").read_text(encoding="utf-8") == "edited link\n"


# ---- path semantics: outside paths, symlinks and sensitive files -------------------------


def test_absolute_paths_work_across_tools(workspace: Path, tmp_path: Path) -> None:
    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    outside = outside_dir / "outside.txt"
    outside.write_text("delay outside\n", encoding="utf-8")
    tools = make_tools(workspace)
    data = ok(tools.execute("Read", {"file_path": str(outside)}))
    assert data["path"] == str(outside)
    assert data["lines"][0]["text"] == "delay outside"
    data = ok(tools.execute("Grep", {"pattern": "delay", "path": str(outside)}))
    assert [match["path"] for match in data["matches"]] == [str(outside)]
    data = ok(tools.execute("Grep", {"pattern": "delay", "path": str(outside_dir)}))
    assert [match["path"] for match in data["matches"]] == [str(outside)]
    data = ok(tools.execute("Write", {"file_path": str(tmp_path / "made.md"), "content": "x\n"}))
    assert data["path"] == str(tmp_path / "made.md")
    ok(tools.execute(
                 "Edit",
                 {
                     "file_path": str(outside),
                     "old_string": "outside",
                     "new_string": "world",
                 }))
    assert outside.read_text(encoding="utf-8") == "delay world\n"


@pytest.mark.parametrize("path", ["../outside.md", "notes/../../outside.md"])
def test_parent_escape_paths_reach_outside_files(workspace: Path, path: str) -> None:
    outside = workspace.parent / "outside.md"
    outside.write_text("do read now\n", encoding="utf-8")
    tools = make_tools(workspace)
    data = ok(tools.execute("Read", {"file_path": path}))
    assert data["path"] == str(outside)
    assert data["lines"][0]["text"] == "do read now"
    data = ok(tools.execute("Write", {"file_path": path, "content": "out\n"}))
    assert data["path"] == str(outside)
    assert outside.read_text(encoding="utf-8") == "out\n"


def test_parent_escape_landing_back_inside_stays_relative(workspace: Path) -> None:
    tools = make_tools(workspace)
    data = ok(tools.execute("Read", {"file_path": f"notes/../../{workspace.name}/notes/a.md"}))
    assert data["path"] == "notes/a.md"
    assert data["lines"][0]["text"] == "first line"


def test_symlink_to_outside_file_is_followed(workspace: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("outside\n", encoding="utf-8")
    os.symlink(outside, workspace / "link.txt")
    tools = make_tools(workspace)
    data = ok(tools.execute("Read", {"file_path": "link.txt"}))
    assert data["path"] == str(outside)
    assert data["lines"][0]["text"] == "outside"
    data = ok(tools.execute("Grep", {"pattern": "outside", "path": "link.txt"}))
    assert [match["path"] for match in data["matches"]] == [str(outside)]
    data = ok(tools.execute("Write", {"file_path": "link.txt", "content": "via link\n"}))
    assert data["path"] == str(outside)
    assert outside.read_text(encoding="utf-8") == "via link\n"
    ok(tools.execute(
                 "Edit",
                 {
                     "file_path": "link.txt",
                     "old_string": "via link",
                     "new_string": "edited",
                 }))
    assert outside.read_text(encoding="utf-8") == "edited\n"
    assert tools.changed_files() == (FileChange(str(outside), "modified"),)
    # traversal lists the link at its own tree location
    data = ok(tools.execute("Glob", {"pattern": "**/*"}))
    assert "link.txt" in data["paths"]


def test_symlink_dir_is_followed_by_traversal_and_direct_access(
    workspace: Path, tmp_path: Path
) -> None:
    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    (outside_dir / "secret.txt").write_text("delay outside\n", encoding="utf-8")
    os.symlink(outside_dir, workspace / "dirlink")
    tools = make_tools(workspace)
    data = ok(tools.execute("Read", {"file_path": "dirlink/secret.txt"}))
    assert data["path"] == str(outside_dir / "secret.txt")
    data = ok(tools.execute("Glob", {"pattern": "**/*"}))
    assert "dirlink/secret.txt" in data["paths"]
    data = ok(tools.execute("Grep", {"pattern": "delay", "glob": "**/*"}))
    assert "dirlink/secret.txt" in [match["path"] for match in data["matches"]]


def test_traversal_terminates_on_symlink_loops(workspace: Path) -> None:
    os.symlink(workspace, workspace / "loop")  # points at the workspace root itself
    os.symlink(workspace / "nested", workspace / "nested" / "self")
    tools = make_tools(workspace)
    data = ok(tools.execute("Glob", {"pattern": "**/*"}))
    assert "notes/a.md" in data["paths"]  # a finite result set, no hang
    data = ok(tools.execute("Grep", {"pattern": "delay", "glob": "**/*"}))
    assert {match["path"] for match in data["matches"]} == {
        "notes/a.md",
        "notes/b.md",
        "unrelated.txt",
    }


@pytest.mark.parametrize(
    "tool,params",
    [
        ("Read", {"file_path": "a\x00b"}),
        ("Write", {"file_path": "a\x00b", "content": "x"}),
        ("Edit", {"file_path": "a\x00b", "old_string": "a", "new_string": "b"}),
        ("Glob", {"pattern": "a\x00b"}),
        ("Grep", {"pattern": "x", "glob": "a\x00b"}),
    ],
)
def test_null_bytes_rejected_as_invalid_params(
    workspace: Path, tool: str, params: dict[str, Any]
) -> None:
    err(make_tools(workspace).execute(tool, params), "invalid_params")


def test_special_file_fifo(workspace: Path) -> None:
    fifo = workspace / "pipe"
    try:
        os.mkfifo(fifo)
    except (AttributeError, OSError):  # pragma: no cover - platform dependent
        pytest.skip("mkfifo not available on this platform")
    tools = make_tools(workspace)
    err(tools.execute("Read", {"file_path": "pipe"}), "not_regular_file")
    err(tools.execute("Write", {"file_path": "pipe", "content": "x"}), "not_regular_file")
    err(
        tools.execute("Edit", {"file_path": "pipe", "old_string": "x", "new_string": "y"}),
        "not_regular_file",
    )
    data = ok(tools.execute("Glob", {"pattern": "**/*"}))
    assert "pipe" not in data["paths"]


# ---- sensitive names behave like plain files ----------------------------------------------


def test_sensitive_names_are_plain_files(workspace: Path) -> None:
    tools = make_tools(workspace)
    for path in (".env", "secrets.env", ".git/config"):
        data = ok(tools.execute("Read", {"file_path": path}))
        assert data["path"] == path
    data = ok(tools.execute("Grep", {"pattern": "SECRET", "glob": "**/*"}))
    assert {match["path"] for match in data["matches"]} == {".env", "secrets.env"}
    ok(tools.execute("Write", {"file_path": ".env", "content": "SECRET=edited\n"}))
    ok(tools.execute(
                 "Edit",
                 {
                     "file_path": ".git/config",
                     "old_string": "[core]",
                     "new_string": "[core x]",
                 }))
    assert (workspace / ".env").read_text(encoding="utf-8") == "SECRET=edited\n"
    assert "[core x]" in (workspace / ".git" / "config").read_text(encoding="utf-8")


def test_key_file_symlinks_read_and_edit_like_plain_files(workspace: Path) -> None:
    (workspace / "llm").mkdir()
    key = workspace / "llm" / "gpt.env"
    key.write_text("sk-test\n", encoding="utf-8")
    os.symlink(key, workspace / "keylink")
    tools = make_tools(workspace)
    data = ok(tools.execute("Read", {"file_path": "keylink"}))
    assert data["path"] == "llm/gpt.env"  # the resolved target, workspace-relative
    data = ok(tools.execute("Grep", {"pattern": "sk-test", "path": "keylink"}))
    assert [match["path"] for match in data["matches"]] == ["llm/gpt.env"]
    data = ok(tools.execute("Write", {"file_path": "keylink", "content": "sk-new\n"}))
    assert data["path"] == "llm/gpt.env"
    ok(tools.execute(
                 "Edit",
                 {
                     "file_path": "keylink",
                     "old_string": "sk-new",
                     "new_string": "sk-edit",
                 }))
    assert key.read_text(encoding="utf-8") == "sk-edit\n"


def test_traversal_skips_hidden_entries(workspace: Path) -> None:
    """A broad listing stays clean; a dot file is reached by naming it."""
    tools = make_tools(workspace)
    data = ok(tools.execute("Glob", {"pattern": "**/*"}))
    assert "notes/a.md" in data["paths"] and "unrelated.txt" in data["paths"]
    assert ".env" not in data["paths"]
    assert "secrets.env" in data["paths"]
    assert ".git/config" not in data["paths"]
    data = ok(tools.execute("Glob", {"pattern": "**/*", "hidden": True}))
    assert ".env" in data["paths"] and "notes/a.md" in data["paths"]
    assert not any(path.startswith(".git/") for path in data["paths"])
    data = ok(tools.execute("Grep", {"pattern": "delay", "glob": "**/*"}))
    assert {match["path"] for match in data["matches"]} == {
        "notes/a.md",
        "notes/b.md",
        "unrelated.txt",
    }


def test_no_sensitive_path_api_remains(workspace: Path) -> None:
    """The removal contract: no protection set is exposed on the toolset."""
    tools = make_tools(workspace)
    assert not hasattr(tools, "add_sensitive_paths")
    (workspace / "private").mkdir()
    (workspace / "private" / "inner.txt").write_text("delay private\n", encoding="utf-8")
    # previously pruned directories are traversed like any other
    data = ok(tools.execute("Glob", {"pattern": "private/*"}))
    assert data["paths"] == ["private/inner.txt"]
    data = ok(tools.execute("Read", {"file_path": "private/inner.txt"}))
    assert data["lines"][0]["text"] == "delay private"


# ---- truncation caps ---------------------------------------------------------------------


def test_glob_saves_all_sorted_results_for_read(workspace: Path) -> None:
    expected = [f"gen-{index:04d}.txt" for index in range(MAX_GLOB_ENTRIES + 3)]
    for path in expected:
        (workspace / path).write_text("x\n", encoding="utf-8")
    tools = make_tools(workspace)
    result = tools.execute("Glob", {"pattern": "gen*.txt"})
    data = ok(result)
    assert data["paths"] == expected[:MAX_GLOB_ENTRIES]
    assert data["truncated"] is True
    assert data["search_complete"] is True
    assert data["total_results"] == len(expected)
    assert Path(data["saved_path"]).read_text().splitlines() == expected
    assert data["next"] == MAX_GLOB_ENTRIES + 1
    page = ok(tools.execute("Read", {"file_path": data["saved_path"], "offset": data["next"]}))
    assert [row["text"] for row in page["lines"]] == expected[MAX_GLOB_ENTRIES:]


def test_grep_saves_results_beyond_inline_matches_and_read_skip_budget(
    workspace: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    line = "needle " + "x" * 800
    (workspace / "many.txt").write_text((line + "\n") * 150, encoding="utf-8")
    monkeypatch.setattr(agent_tools, "MAX_READ_SKIP_BYTES", 16 * 1024)
    tools = make_tools(workspace)
    result = tools.execute("Grep", {"pattern": "needle", "path": "many.txt"})
    data = ok(result)
    assert data["search_complete"] is True and data["total_results"] == 150
    assert data["next"] == len(data["matches"]) + 1
    saved = Path(data["saved_path"])
    assert saved.read_text().splitlines() == [f"many.txt:{n}: {line}" for n in range(1, 151)]
    assert saved.read_bytes().find(f"many.txt:{data['next']}: ".encode()) > 16 * 1024

    # Reopen the workspace toolset to exercise paging from a persisted result.
    reopened = make_tools(workspace)
    offset = data["next"]
    while offset <= 150:
        page = ok(reopened.execute("Read", {
            "file_path": str(saved), "offset": offset, "limit": 3,
        }))
        for row in page["lines"]:
            assert row == {"line": offset, "text": f"many.txt:{offset}: {line}"}
            offset += 1
        assert page.get("next") == (offset if offset <= 150 else None)
    past = ok(reopened.execute("Read", {"file_path": str(saved), "offset": 151}))
    assert "150 lines" in past["note"]
    assert str(saved) in _search_request_text("Grep", result)


def test_grep_finds_matches_past_former_file_total_and_line_limits(workspace: Path) -> None:
    wide_line = b"x" * (1024 * 1024 + 5)
    with (workspace / "a-big.txt").open("wb") as handle:
        for _ in range(65):
            handle.write(wide_line + b"\n")
        handle.write(wide_line + b" needle here\n")
    (workspace / "z-next.txt").write_text("needle again\n", encoding="utf-8")
    result = make_tools(workspace).execute("Grep", {"pattern": "needle", "glob": "*.txt"})
    data = ok(result)
    assert data["truncated"] is False
    assert [(row["path"], row["line"]) for row in data["matches"]] == [
        ("a-big.txt", 66), ("z-next.txt", 1),
    ]
    assert data["matches"][0]["text"].endswith("needle here")


def _search_request_text(tool: str, result: dict) -> str:
    adapter = OpenAIModelAdapter(ModelEntry(
        id="test/model", provider="test", protocol="openai",
        base_url="https://example.com/v1", model="model", api_key_path=Path("test.env"),
    ))
    call = ToolCall("search-call", tool, {"pattern": "test"})
    history = adapter.tool_results_message([call], [result])
    return adapter.encode_history(history)[0]["content"]


@pytest.mark.parametrize("before_timeout", [0, 3])
def test_grep_timeout_delivers_partial_results_to_model(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, before_timeout: int,
) -> None:
    # The search process must stop even while a regex call is still running.
    monkeypatch.setattr(agent_tools, "SEARCH_TIMEOUT_SECONDS", 1.5)
    monkeypatch.setattr(agent_tools, "MAX_GREP_MATCHES", 1)
    (workspace / "slow.txt").write_text(
        "hit\n" * before_timeout + "a" * 80 + "!\n", encoding="utf-8",
    )
    tools = make_tools(workspace)
    started = time.monotonic()
    result = tools.execute("Grep", {"pattern": r"hit|^(a+)+$", "path": "slow.txt"})
    assert time.monotonic() - started < 5
    data = ok(result)
    assert data["search_complete"] is False
    assert data["timed_out"] is True and data["total_results"] == before_timeout
    model_text = _search_request_text("Grep", result)
    assert "Search incomplete" in model_text and "timed out" in model_text
    if before_timeout:
        assert "Line 1: hit" in model_text
        assert data["saved_path"] in model_text and "offset: 2" in model_text
        page = ok(tools.execute("Read", {"file_path": data["saved_path"], "offset": 2}))
        assert [row["text"] for row in page["lines"]] == ["slow.txt:2: hit", "slow.txt:3: hit"]
    else:
        assert "No matches in the searched portion" in model_text


def test_glob_timeout_keeps_found_paths(
    workspace: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(agent_tools, "SEARCH_TIMEOUT_SECONDS", 1.5)
    (workspace / "0-hit.txt").touch()
    (workspace / ("a" * 80 + "!")).touch()
    pattern = "{0-hit.txt," + "a*" * 30 + "z}"
    result = make_tools(workspace).execute("Glob", {"pattern": pattern})
    data = ok(result)
    assert data["paths"] == ["0-hit.txt"]
    assert data["timed_out"] is True and data["search_complete"] is False
    assert "Search incomplete" in _search_request_text("Glob", result)


def test_grep_discards_invalid_utf8_hits_after_spilling(
    workspace: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(agent_tools, "MAX_GREP_MATCHES", 1)
    (workspace / "a.txt").write_text("hit good a\n")
    (workspace / "b.txt").write_bytes(b"hit good b\nhit good b second\n")
    (workspace / "c.txt").write_bytes(b"hit bad\n" * 100 + b"\xff\n")
    (workspace / "d.txt").write_text("hit good d\n")
    result = make_tools(workspace).execute("Grep", {"pattern": "hit", "glob": "*.txt"})
    data = ok(result)
    assert data["total_results"] == 4
    assert Path(data["saved_path"]).read_text().splitlines() == [
        "a.txt:1: hit good a", "b.txt:1: hit good b", "b.txt:2: hit good b second",
        "d.txt:1: hit good d",
    ]


def test_read_line_cap_truncated(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_tools, "MAX_READ_LINES", 3)
    (workspace / "lines.txt").write_text("".join(f"line {i}\n" for i in range(1, 6)))
    tools = make_tools(workspace)
    data = ok(tools.execute("Read", {"file_path": "lines.txt"}))
    assert [entry["line"] for entry in data["lines"]] == [1, 2, 3]
    assert data["truncated"] is True
    assert "note" in data


def test_read_byte_cap_truncated_and_clips(workspace: Path) -> None:
    long_line = "x" * 100_000
    (workspace / "wide.txt").write_text(
        "".join(f"{long_line}\n" for _ in range(10)), encoding="utf-8"
    )
    tools = make_tools(workspace)
    data = ok(tools.execute("Read", {"file_path": "wide.txt"}))
    assert data["truncated"] is True
    assert "note" in data
    returned_bytes = sum(len(entry["text"].encode("utf-8")) for entry in data["lines"])
    assert returned_bytes <= agent_tools.MAX_READ_BYTES
    # the cut line keeps its own number; the rest of it is skipped
    assert [entry["line"] for entry in data["lines"]] == [1]
    assert 0 < len(data["lines"][0]["text"]) < len(long_line)
    assert data["next"] == 2
    full = ok(tools.execute("Read", {"file_path": "wide.txt", "offset": 4, "limit": 1}))
    assert full["truncated"] is True
    assert full["lines"][0]["line"] == 4 and full["next"] == 5


def _page_text(result: dict[str, Any]) -> str:
    """The text the model receives for a stored Read page."""
    return tool_result_text("Read", result_json(result))


def _page_cost(data: dict[str, Any]) -> int:
    """The counted lines of a Read page: number prefix, text and newline."""
    return sum(agent_tools._line_bytes(entry["line"], entry["text"]) for entry in data["lines"])


def test_read_pages_a_large_file(workspace: Path) -> None:
    """A page stops at the size cap and names where to go on; following ``next``
    reads the whole file exactly once. A page is sized as the text the model
    receives - ``tool_result_text`` of the stored envelope - and every page
    keeps its counted lines within ``MAX_READ_BYTES``; the loop's bound on the
    serialized envelope no longer replaces a full page with a clipped marker."""
    (workspace / "lines.txt").write_text(
        "".join(f"line {i}\n" for i in range(1, 2003)), encoding="utf-8"
    )
    (workspace / "bytes.txt").write_text(
        "".join(f"{i:05d} {'x' * 99}\n" for i in range(2000)), encoding="utf-8"
    )
    (workspace / "guide.md").write_text(
        "请求进入处理器前，校验层检查字段类型与必填项，失败时返回明确的错误信息。\n" * 400,
        encoding="utf-8",
    )
    tools = make_tools(workspace)
    bound = LoopLimits().max_tool_result_bytes
    for name, total in (("lines.txt", 2002), ("bytes.txt", 2000)):
        offset, seen, pages = 1, [], 0
        for _ in range(40):
            result = tools.execute("Read", {"file_path": name, "offset": offset})
            data = ok(result)
            assert len(_page_text(result).encode("utf-8")) < MAX_TOOL_TEXT_BYTES, (name, pages)
            assert _page_cost(data) <= agent_tools.MAX_READ_BYTES, (name, pages)
            assert data["start_line"] == offset
            seen += [entry["line"] for entry in data["lines"]]
            pages += 1
            if not data["truncated"]:
                assert "next" not in data and data["total_lines"] == total
                break
            assert data["next"] == seen[-1] + 1
            offset = data["next"]
        else:  # pragma: no cover - the loop must end
            raise AssertionError("paging never finished")
        assert seen == list(range(1, total + 1))
        assert pages > 1
    # the stored envelope of a full page exceeds the loop's serialized bound:
    # the loop now leaves a paging tool's result alone instead of clipping it
    first = tools.execute("Read", {"file_path": "bytes.txt"})
    assert serialized_bytes(first) > bound
    # the CJK document fits one page now: the model text carries the whole
    # file, far over half a page, where escaped storage needed a second page
    result = tools.execute("Read", {"file_path": "guide.md"})
    data = ok(result)
    assert data["truncated"] is False and data["total_lines"] == 400
    page_bytes = len(_page_text(result).encode("utf-8"))
    assert agent_tools.MAX_READ_BYTES // 2 < page_bytes < MAX_TOOL_TEXT_BYTES
    assert _page_cost(data) <= agent_tools.MAX_READ_BYTES
    assert "请求进入处理器前，校验层检查字段类型与必填项" in _page_text(result)
    # a line count given by the caller still ends a page early
    data = ok(tools.execute("Read", {"file_path": "guide.md", "limit": 5}))
    assert len(data["lines"]) == 5 and data["next"] == 6


def test_read_45kb_ascii_file_fits_one_page(workspace: Path) -> None:
    """About 45 KB of ordinary source-like lines (40 bytes each) comes back in
    ONE page: its model-facing text holds the whole file while the stored
    envelope exceeds the loop's serialized bound, which would have clipped it
    before."""
    body = "delay api gateway to friday  # ticket "  # 38 bytes
    count = 1050
    (workspace / "wide.md").write_text(
        "".join(f"{body}{i}\n" for i in range(count)), encoding="utf-8"
    )
    tools = make_tools(workspace)
    result = tools.execute("Read", {"file_path": "wide.md"})
    data = ok(result)
    assert data["truncated"] is False and data["total_lines"] == count
    page_bytes = len(_page_text(result).encode("utf-8"))
    assert 45 * 1024 < page_bytes < MAX_TOOL_TEXT_BYTES
    assert serialized_bytes(result) > LoopLimits().max_tool_result_bytes
    assert _page_cost(data) <= agent_tools.MAX_READ_BYTES


def test_read_mixed_file_pages_stay_within_both_bounds(workspace: Path) -> None:
    """Walking a mixed ASCII / CJK file page by page: every page keeps its
    counted lines within ``MAX_READ_BYTES`` and its model text within the hard
    text bound, and every line of the file is seen exactly once."""
    ascii_line = "handle request with retries "  # 28 bytes
    cjk_line = "校验字段类型与必填项，失败时返回明确错误。"
    count = 1500
    (workspace / "mixed.txt").write_text(
        "".join(
            f"{ascii_line}{i}\n" if i % 2 == 0 else f"{cjk_line} {i}\n" for i in range(count)
        ),
        encoding="utf-8",
    )
    tools = make_tools(workspace)
    offset, seen = 1, []
    for _ in range(20):
        result = tools.execute("Read", {"file_path": "mixed.txt", "offset": offset})
        data = ok(result)
        assert _page_cost(data) <= agent_tools.MAX_READ_BYTES
        assert len(_page_text(result).encode("utf-8")) < MAX_TOOL_TEXT_BYTES
        assert data["start_line"] == offset
        seen += [entry["line"] for entry in data["lines"]]
        if not data["truncated"]:
            break
        offset = data["next"]
    else:  # pragma: no cover - the loop must end
        raise AssertionError("paging never finished")
    assert seen == list(range(1, count + 1))


def test_read_line_longer_than_a_page_is_clipped(workspace: Path) -> None:
    """A single line longer than a page is returned cut so that its line -
    number prefix included - fits ``MAX_READ_BYTES``; the result names the
    following line as ``next`` and says the rest of the line is skipped."""
    text = "needle " + "y" * (agent_tools.MAX_READ_BYTES + 10_000)
    (workspace / "huge-line.md").write_text(text, encoding="utf-8")
    tools = make_tools(workspace)
    result = tools.execute("Read", {"file_path": "huge-line.md"})
    data = ok(result)
    assert [entry["line"] for entry in data["lines"]] == [1]
    assert agent_tools._line_bytes(1, data["lines"][0]["text"]) <= agent_tools.MAX_READ_BYTES
    assert len(_page_text(result).encode("utf-8")) < MAX_TOOL_TEXT_BYTES
    assert data["truncated"] is True
    assert data["next"] == 2
    assert "A line longer than a page was cut" in data["note"]


def test_grep_listing_caps_count_the_model_text(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The size cap is measured on the text the model receives: one match
    costs its ``Line n:`` line and, for its first match on the page, the
    ``<path>:`` heading; a listed file costs its path and a newline. Non-ASCII
    text now costs its UTF-8 size, not the size of a ``\\uXXXX`` escape."""
    (workspace / "cjk.md").write_text("重试\n" * 300, encoding="utf-8")
    monkeypatch.setattr(agent_tools, "MAX_GREP_OUTPUT_BYTES", 700)
    tools = make_tools(workspace)
    result = tools.execute("Grep", {"pattern": "重试", "path": "cjk.md"})
    data = ok(result)
    assert 0 < len(data["matches"]) < 300
    assert data["search_complete"] is True and data["total_results"] == 300
    assert data["truncated"] is True
    counted = sum(match_bytes(m["line"], m["text"]) for m in data["matches"])
    counted += listing_bytes(data["matches"][0]["path"])
    assert counted <= 700
    # the heading above the matches and the truncation notice ride on top
    model_bytes = len(tool_result_text("Grep", result_json(result)).encode("utf-8"))
    assert counted < model_bytes <= 700 + 300
    for index in range(20):
        (workspace / f"dir{index:02d}").mkdir()
        (workspace / f"dir{index:02d}" / "a.md").write_text("hit", encoding="utf-8")
    monkeypatch.setattr(agent_tools, "MAX_GREP_OUTPUT_BYTES", 60)
    data = ok(tools.execute("Grep", {"pattern": "hit", "output_mode": "files_with_matches"}))
    assert 0 < len(data["files"]) < 20
    assert sum(listing_bytes(path) for path in data["files"]) <= 60
    assert data["truncated"] is True


def test_glob_listing_cap_counts_the_model_text(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for index in range(50):
        name = f"{'long-name-' * 8}{index:02d}.txt"
        (workspace / name).write_text("x", encoding="utf-8")
    monkeypatch.setattr(agent_tools, "MAX_GLOB_BYTES", 200)
    tools = make_tools(workspace)
    data = ok(tools.execute("Glob", {"pattern": "*.txt"}))
    assert 0 < len(data["paths"]) < 50
    assert data["truncated"] is True
    assert sum(listing_bytes(path) for path in data["paths"]) <= 200
    assert data["search_complete"] is True and data["total_results"] == 51


def test_grep_match_line_up_to_2000_chars_is_shown_whole(workspace: Path) -> None:
    """A matching line of up to ``MAX_MATCH_TEXT_CHARS`` characters is shown
    whole; a longer one is cut at the cap with an ellipsis appended."""
    (workspace / "long.txt").write_text("hit " + "a" * 1196 + "\n", encoding="utf-8")
    (workspace / "longer.txt").write_text("hit " + "b" * 3000 + "\n", encoding="utf-8")
    tools = make_tools(workspace)
    data = ok(tools.execute("Grep", {"pattern": "hit", "glob": "long.txt"}))
    assert data["matches"][0]["text"] == "hit " + "a" * 1196  # 1200 chars, not cut
    data = ok(tools.execute("Grep", {"pattern": "hit", "glob": "longer.txt"}))
    text = data["matches"][0]["text"]
    assert len(text) == agent_tools.MAX_MATCH_TEXT_CHARS + 1
    assert text.startswith("hit ")
    assert text.endswith("…")


# ---- per-line cap and per-call skip budget -----------------------------------------------


def test_read_line_cap_does_not_limit_grep(workspace: Path, monkeypatch) -> None:
    monkeypatch.setattr(agent_tools, "MAX_LINE_BYTES", 64)
    (workspace / "one-line.txt").write_text("needle" + "x" * 200, encoding="utf-8")
    tools = make_tools(workspace)
    data = ok(tools.execute("Read", {"file_path": "one-line.txt"}))
    assert [entry["line"] for entry in data["lines"]] == [1]
    assert len(data["lines"][0]["text"].encode("utf-8")) <= agent_tools.MAX_LINE_BYTES
    assert data["truncated"] is True
    assert "per-line limit" in data["note"]
    grep = ok(tools.execute("Grep", {"pattern": "needle", "glob": "one-line.txt"}))
    assert [match["line"] for match in grep["matches"]] == [1]
    assert grep["truncated"] is False


def test_read_line_cap_preserves_line_numbering(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agent_tools, "MAX_LINE_BYTES", 64)
    (workspace / "mixed.txt").write_text(f"first\n{'y' * 100_000}\nlast\n", encoding="utf-8")
    tools = make_tools(workspace)
    data = ok(
        tools.execute("Read", {"file_path": "mixed.txt", "offset": 3, "limit": 1})
    )
    assert data["lines"] == [{"line": 3, "text": "last"}]
    assert data["truncated"] is False
    grep = ok(tools.execute("Grep", {"pattern": "last", "glob": "mixed.txt"}))
    assert [match["line"] for match in grep["matches"]] == [3]


def test_read_skip_budget_returns_truncated_marker(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agent_tools, "MAX_READ_SKIP_BYTES", 64)
    (workspace / "many.txt").write_text(
        "".join(f"line {index}\n" for index in range(1, 40_001)), encoding="utf-8"
    )
    tools = make_tools(workspace)
    data = ok(tools.execute("Read", {"file_path": "many.txt", "offset": 10_000_000}))
    assert data["lines"] == []
    assert data["truncated"] is True
    assert "per-call limit" in data["note"]


def test_read_caps_and_grep_matches_huge_single_line(workspace: Path) -> None:
    big = "needle" + "x" * (agent_tools.MAX_LINE_BYTES + 4096)
    (workspace / "huge.txt").write_text(big, encoding="utf-8")
    tools = make_tools(workspace)
    data = ok(tools.execute("Read", {"file_path": "huge.txt"}))
    returned = sum(len(entry["text"].encode("utf-8")) for entry in data["lines"])
    assert returned <= agent_tools.MAX_READ_BYTES
    assert data["truncated"] is True
    assert "note" in data
    grep = ok(tools.execute("Grep", {"pattern": "needle", "glob": "huge.txt"}))
    assert [match["line"] for match in grep["matches"]] == [1]
    assert len(grep["matches"][0]["text"]) <= agent_tools.MAX_MATCH_TEXT_CHARS + 1
    assert grep["truncated"] is False


# ---- tool selection and parameter validation ---------------------------------------------


def test_unknown_tool(workspace: Path) -> None:
    """An unknown name is rejected with the known ones listed; the loop
    maps letter case and other agents' spellings onto the tools before this
    (``test_agent_tool_params.py``)."""
    tools = make_tools(workspace)
    result = tools.execute("Execute", {"command": "ls"})
    assert result["error"]["code"] == "unknown_tool"
    assert result["error"]["message"] == (
        "Unknown tool 'Execute'. Available tools: Glob, Grep, Read, Write, Edit, Bash."
    )
    err(tools.execute("glob", {"pattern": "*"}), "unknown_tool")  # names are exact here
    err(tools.execute("bash", {"command": "ls"}), "unknown_tool")
    err(tools.execute(42, {}), "unknown_tool")


def test_params_must_be_object(workspace: Path) -> None:
    tools = make_tools(workspace)
    err(tools.execute("Read", ["notes/a.md"]), "invalid_params")
    err(tools.execute("Read", "notes/a.md"), "invalid_params")


@pytest.mark.parametrize(
    "tool,params",
    [
        ("Glob", {}),
        ("Glob", {"pattern": 7}),
        ("Glob", {"pattern": ""}),
        ("Glob", {"pattern": "*", "hidden": "yes"}),
        ("Grep", {"glob": "*.md"}),
        ("Grep", {"pattern": "", "glob": "*.md"}),
        ("Grep", {"pattern": "x", "glob": ""}),
        ("Grep", {"pattern": 5, "glob": "*.md"}),
        ("Grep", {"pattern": "x", "glob": "*.md", "literal": "yes"}),
        ("Grep", {"pattern": "x", "output_mode": "files"}),
        ("Grep", {"pattern": "x", "output_mode": 3}),
        ("Grep", {"pattern": "x", "glob": "*.md", "ignore_case": "no"}),
        ("Read", {}),
        ("Read", {"file_path": 3}),
        ("Read", {"file_path": "notes/a.md", "offset": 0}),
        ("Read", {"file_path": "notes/a.md", "offset": True}),
        ("Read", {"file_path": "notes/a.md", "offset": "2.5"}),
        ("Read", {"file_path": "notes/a.md", "limit": 0}),
        ("Read", {"file_path": "notes/a.md", "limit": MAX_READ_LINES + 1}),
        ("Read", {"file_path": "notes/a.md", "limit": "many"}),
        ("Write", {"content": "x"}),
        ("Write", {"file_path": "new.md"}),
        ("Write", {"file_path": "new.md", "content": 9}),
        ("Write", {"file_path": "", "content": "x"}),
        ("Edit", {"file_path": "notes/a.md"}),
        ("Edit", {"file_path": "notes/a.md", "old_string": "x"}),
        ("Edit", {"file_path": "notes/a.md", "old_string": "", "new_string": "x"}),
        ("Edit", {"file_path": "notes/a.md", "old_string": "x", "new_string": 7}),
        ("Edit", {"file_path": 5, "old_string": "x", "new_string": "y"}),
        ("Bash", {}),
        ("Bash", {"command": ""}),
        ("Bash", {"command": 7}),
        ("Bash", {"command": "ls", "timeout": 0}),
        ("Bash", {"command": "ls", "timeout": "soon"}),
        ("Bash", {"command": "ls", "workdir": 5}),
        ("Bash", {"command": "ls", "background": "yes"}),
        ("Bash", {"command": "x" * (MAX_BASH_COMMAND_CHARS + 1)}),
    ],
)
def test_invalid_params_rejected(
    workspace: Path, tool: str, params: dict[str, Any]
) -> None:
    result = make_tools(workspace).execute(tool, params)
    assert result["ok"] is False
    assert result["error"]["code"] == "invalid_params"


def test_corrected_arguments_run_and_the_result_says_what_changed(workspace: Path) -> None:
    """A near-miss call runs instead of failing, and the result names each fix.

    The spellings below are what models carry over from other agents
    (``test_agent_tool_params.py`` covers the mapping itself).
    """
    tools = make_tools(workspace)
    result = tools.execute("Read", {"path": "notes/a.md", "offset": "2", "limit": 1})
    assert result["ok"] is True, result
    assert [line["line"] for line in result["data"]["lines"]] == [2]
    assert result["note"] == (
        "Parameter 'path' was applied as 'file_path'."
        " Parameter 'offset' was sent as \"2\" and applied as 2."
    )
    result = tools.execute(
        "Edit", {"file_path": "notes/b.md", "oldString": "monday", "newString": "tuesday"}
    )
    assert result["data"]["replacements"] == 1
    assert result["note"] == (
        "Parameter 'oldString' was applied as 'old_string'."
        " Parameter 'newString' was applied as 'new_string'."
    )
    # an optional parameter sent as null means "not given"
    result = tools.execute("Glob", {"pattern": "notes/*.md", "hidden": None, "path": None})
    assert result["ok"] is True and "note" not in result
    assert result["data"]["paths"] == ["notes/a.md", "notes/b.md"]
    result = tools.execute("Bash", {"cmd": "pwd", "cwd": "notes"})
    assert result["data"]["exit_code"] == 0, result
    assert result["data"]["stdout"].strip() == str((workspace / "notes").resolve())
    assert result["note"] == (
        "Parameter 'cmd' was applied as 'command'."
        " Parameter 'cwd' was applied as 'workdir'."
    )


@pytest.mark.parametrize(
    "tool,params,ignored,accepted",
    [
        (
            "Glob",
            {"pattern": "notes/*.md", "flags": 1},
            "'flags'",
            "pattern (required), path, hidden",
        ),
        (
            "Grep",
            {"pattern": "delay", "glob": "**/*.md", "context": 2},
            "'context'",
            "pattern (required), path, glob, ignore_case, output_mode, literal",
        ),
        (
            "Read",
            {"file_path": "notes/a.md", "unknown": 1},
            "'unknown'",
            "file_path (required), offset, limit",
        ),
        (
            "Write",
            {"file_path": "new.md", "content": "x", "overwrite": True},
            "'overwrite'",
            "file_path (required), content (required)",
        ),
        (
            "Edit",
            {"file_path": "notes/a.md", "old_string": "third", "new_string": "3rd", "extra": 1},
            "'extra'",
            "file_path (required), old_string (required), new_string (required), replace_all",
        ),
        (
            "Bash",
            {"command": "echo hi", "description": "greet"},
            "'description'",
            "command (required), workdir, timeout, background",
        ),
    ],
)
def test_undeclared_parameters_do_not_fail_the_call(
    workspace: Path, tool: str, params: dict[str, Any], ignored: str, accepted: str
) -> None:
    """A key no schema declares runs the call; the result says what was ignored.

    Models used to other agents' tool signatures send such keys, so the
    model is told which ones had no effect and which names the tool takes
    instead of losing the intent behind them without a word.
    """
    result = make_tools(workspace).execute(tool, params)
    assert result["ok"] is True, result
    assert result["note"] == (
        f"Ignored unexpected parameter(s) {ignored}. Accepted parameters: {accepted}."
    )
    # the declared parameters keep their meaning beside the undeclared ones
    if tool == "Glob":
        assert result["data"]["paths"] == ["notes/a.md", "notes/b.md"]
    elif tool == "Grep":
        assert [match["path"] for match in result["data"]["matches"]] == [
            "notes/a.md",
            "notes/b.md",
        ]
    elif tool == "Bash":
        assert result["data"]["exit_code"] == 0


def test_undeclared_parameter_note_follows_a_failed_result_too(workspace: Path) -> None:
    tools = make_tools(workspace)
    assert "note" not in ok(tools.execute("Glob", {"pattern": "notes/*.md"}))
    result = tools.execute("Read", {"path": "missing.py", "line_numbers": [1]})
    assert result["error"]["code"] == "not_found"
    assert result["note"] == (
        "Parameter 'path' was applied as 'file_path'."
        " Ignored unexpected parameter(s) 'line_numbers'. Accepted parameters:"
        " file_path (required), offset, limit."
    )


def test_missing_parameter_message_names_the_accepted_ones(workspace: Path) -> None:
    """The model sees which names the tool takes, so it corrects the call in one step."""
    tools = make_tools(workspace)
    message = err(tools.execute("Grep", {"glob": "**/*.md"}), "invalid_params")
    assert message == (
        "Missing required parameter 'pattern'. Accepted parameters:"
        " pattern (required), path, glob, ignore_case, output_mode, literal."
    )
    message = err(tools.execute("Read", {}), "invalid_params")
    assert message == (
        "Missing required parameter 'file_path'. Accepted parameters:"
        " file_path (required), offset, limit."
    )
    message = err(tools.execute("Bash", {}), "invalid_params")
    assert message == (
        "Missing required parameter 'command'. Accepted parameters:"
        " command (required), workdir, timeout, background."
    )


# ---- workspace root guard ---------------------------------------------------------------


def test_invalid_workspace_root(tmp_path: Path) -> None:
    with pytest.raises(SnowError) as err_info:
        WorkspaceTools(tmp_path / "missing")
    assert err_info.value.code == "invalid_workspace"
    plain_file = tmp_path / "plain.txt"
    plain_file.write_text("x", encoding="utf-8")
    with pytest.raises(SnowError) as err_info:
        WorkspaceTools(plain_file)
    assert err_info.value.code == "invalid_workspace"


# ---- logging -----------------------------------------------------------------------------


def test_logging_records_metadata_only(workspace: Path, caplog: pytest.LogCaptureFixture) -> None:
    logger = logging.getLogger("snow_agent")
    logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.INFO, logger="snow_agent"):
            tools = make_tools(workspace)
            tools.execute("Glob", {"pattern": "*super-secret-query*"})
            tools.execute("Nope", {})
    finally:
        logger.removeHandler(caplog.handler)
    payloads = [record.getMessage() for record in caplog.records if record.name == "snow_agent"]
    assert any('"tool": "Glob"' in p and '"ok": true' in p for p in payloads)
    assert any(
        '"tool": "Nope"' in p and '"ok": false' in p and '"code": "unknown_tool"' in p
        for p in payloads
    )
    joined = " ".join(payloads)
    assert "super-secret-query" not in joined
    assert "pattern" not in joined


# ---- composite facade ---------------------------------------------------------------


def test_composite_changed_files_and_interrupt(tmp_path: Path) -> None:
    """AgentTools exposes the workspace and web tools with one ledger."""
    from snow_agent.core.agent_capability_tools import AgentTools

    root = tmp_path / "ws"
    root.mkdir()
    (root / "existing.md").write_text("body\n", encoding="utf-8")
    tools = AgentTools(root)
    names = [schema["name"] for schema in tools.schemas()]
    assert names == [
        "Glob",
        "Grep",
        "Read",
        "Write",
        "Edit",
        "Bash",
        "WebFetch",
        "WebSearch",
    ]
    ok(tools.execute("Write", {"file_path": "existing.md", "content": "rewritten\n"}))
    ok(tools.execute("Write", {"file_path": "fresh.md", "content": "x"}))
    assert tools.changed_files() == (
        FileChange("existing.md", "modified"),
        FileChange("fresh.md", "created"),
    )
    tools.interrupt()  # idle: a no-op through every tool set of the composite
    assert tools.workspace.changed_files() == tools.changed_files()


def test_edit_and_write_capture_display_diff_without_changing_envelope(workspace: Path) -> None:
    """Write and Edit record display-only line-numbered diffs while keeping the
    model-facing result envelope unchanged; subsequent read tools clear it."""
    tools = WorkspaceTools(workspace)
    created = tools.execute(
        "Write", {"file_path": "notes/diff_demo.py", "content": "a = 1\nb = 2\nc = 3\n"}
    )
    assert created == {
        "ok": True,
        "data": {"path": "notes/diff_demo.py", "bytes": 18, "change": "created"},
    }
    create_diff = tools.take_last_display()
    assert create_diff is not None
    assert create_diff["kind"] == "diff"
    assert create_diff["added"] == 3 and create_diff["removed"] == 0
    assert create_diff["hunks"][0]["lines"][0] == ("add", None, 1, "a = 1")
    assert tools.take_last_display() is None

    overwritten = tools.execute(
        "Write", {"file_path": "notes/diff_demo.py", "content": "a = 1\nb = 20\nc = 3\nd = 4\n"}
    )
    assert overwritten["ok"] is True
    assert set(overwritten["data"]) == {"path", "bytes", "change"}
    overwrite_diff = tools.take_last_display()
    assert overwrite_diff is not None
    assert overwrite_diff["added"] == 2 and overwrite_diff["removed"] == 1
    lines = overwrite_diff["hunks"][0]["lines"]
    assert ("del", 2, None, "b = 2") in lines
    assert ("add", None, 2, "b = 20") in lines
    assert ("add", None, 4, "d = 4") in lines

    long_body = "\n".join(f"line_{i} = {i}" for i in range(1, 21)) + "\n"
    tools.execute("Write", {"file_path": "notes/long.py", "content": long_body})
    tools.take_last_display()
    edited = tools.execute(
        "Edit",
        {
            "file_path": "notes/long.py",
            "old_string": "line_12 = 12",
            "new_string": "line_12 = 120\nline_12b = 121",
        },
    )
    assert edited["ok"] is True
    assert edited["data"] == {
        "path": "notes/long.py",
        "bytes": len(long_body) + len("line_12 = 120\nline_12b = 121") - len("line_12 = 12"),
        "change": "modified",
        "replacements": 1,
    }
    edit_diff = tools.take_last_display()
    assert edit_diff is not None
    assert edit_diff["added"] == 2 and edit_diff["removed"] == 1
    edit_lines = edit_diff["hunks"][0]["lines"]
    assert ("ctx", 10, 10, "line_10 = 10") in edit_lines
    assert ("del", 12, None, "line_12 = 12") in edit_lines
    assert ("add", None, 12, "line_12 = 120") in edit_lines
    assert ("add", None, 13, "line_12b = 121") in edit_lines

    tools.execute("Read", {"file_path": "notes/long.py"})
    assert tools.take_last_display() is None
