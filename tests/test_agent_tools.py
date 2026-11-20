"""Unit tests for the built-in agent workspace tools.

Covers the four tool happy paths, path-safety rejections (absolute paths,
parent escapes, symlink escapes, special files), sensitive-file skipping and
direct-access refusals, truncation caps on Glob / Grep / Read, literal grep
semantics, parameter validation and the workspace-root guard. The agent loop
phases built on top of this module rely on the exact result envelopes and
error codes pinned here.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

import pytest

from snow_agent.core import agent_tools
from snow_agent.core.agent_tools import (
    MAX_GLOB_ENTRIES,
    MAX_GREP_MATCHES,
    MAX_READ_LINES,
    MAX_WRITE_BYTES,
    WorkspaceTools,
)
from snow_agent.core.errors import SnowError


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


def make_tools(root: Path, sensitive: list[Path] | None = None) -> WorkspaceTools:
    return WorkspaceTools(root, sensitive_paths=sensitive or [])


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
    assert [schema["name"] for schema in schemas] == ["Glob", "Grep", "Read", "Write"]
    for schema in schemas:
        assert schema["type"] == "function"
        assert schema["description"]
        params = schema["parameters"]
        assert params["type"] == "object"
        assert params["additionalProperties"] is False
        assert isinstance(params["required"], list)
    read_props = schemas[2]["parameters"]["properties"]
    assert read_props["start_line"]["minimum"] == 1
    assert read_props["line_count"]["maximum"] == MAX_READ_LINES
    assert schemas[2]["parameters"]["required"] == ["path"]
    write_props = schemas[3]["parameters"]["properties"]
    assert write_props["content"]["maxLength"] == MAX_WRITE_BYTES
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


# ---- Grep happy paths --------------------------------------------------------------


def test_grep_happy_path(workspace: Path) -> None:
    tools = make_tools(workspace)
    data = ok(tools.execute("Grep", {"query": "delay", "pattern": "**/*.md"}))
    assert data["truncated"] is False
    assert data["matches"] == [
        {"path": "notes/a.md", "line": 2, "text": "delay api gateway to friday"},
        {"path": "notes/b.md", "line": 1, "text": "delay docs review to monday"},
    ]


def test_grep_single_file_direct_mode(workspace: Path) -> None:
    tools = make_tools(workspace)
    data = ok(tools.execute("Grep", {"query": "delay", "pattern": "notes/a.md"}))
    assert data["matches"] == [
        {"path": "notes/a.md", "line": 2, "text": "delay api gateway to friday"}
    ]
    data = ok(tools.execute("Grep", {"query": "absent", "pattern": "notes/a.md"}))
    assert data["matches"] == []


def test_grep_literal_not_regex(workspace: Path) -> None:
    (workspace / "regex.md").write_text(
        "has a.*b literally\nhas axxxb too\nplain\n", encoding="utf-8"
    )
    tools = make_tools(workspace)
    data = ok(tools.execute("Grep", {"query": "a.*b", "pattern": "regex.md"}))
    assert [m["line"] for m in data["matches"]] == [1]
    data = ok(tools.execute("Grep", {"query": "func(", "pattern": "regex.md"}))
    assert data["matches"] == []


def test_grep_skips_non_utf8_files(workspace: Path) -> None:
    (workspace / "blob.bin").write_bytes(b"\xff\xfe\x00 delay nowhere \x89png")
    tools = make_tools(workspace)
    data = ok(tools.execute("Grep", {"query": "delay", "pattern": "**/*"}))
    assert all(match["path"] != "blob.bin" for match in data["matches"])
    message = err(tools.execute("Grep", {"query": "delay", "pattern": "blob.bin"}), "not_utf8")
    assert message


# ---- Read happy paths --------------------------------------------------------------


def test_read_happy_path_and_defaults(workspace: Path) -> None:
    tools = make_tools(workspace)
    data = ok(tools.execute("Read", {"path": "notes/a.md"}))
    assert data == {
        "path": "notes/a.md",
        "start_line": 1,
        "lines": [
            {"line": 1, "text": "first line"},
            {"line": 2, "text": "delay api gateway to friday"},
            {"line": 3, "text": "third"},
        ],
        "truncated": False,
    }
    windowed = ok(
        tools.execute("Read", {"path": "notes/a.md", "start_line": 2, "line_count": 1})
    )
    assert windowed["lines"] == [{"line": 2, "text": "delay api gateway to friday"}]
    assert windowed["start_line"] == 2
    assert windowed["truncated"] is True
    assert "note" in windowed


def test_read_window_at_eof_is_not_truncated(workspace: Path) -> None:
    tools = make_tools(workspace)
    data = ok(tools.execute("Read", {"path": "notes/a.md", "start_line": 3, "line_count": 5}))
    assert data["lines"] == [{"line": 3, "text": "third"}]
    assert data["truncated"] is False
    exact = ok(tools.execute("Read", {"path": "notes/a.md", "line_count": 3}))
    assert len(exact["lines"]) == 3
    assert exact["truncated"] is False


def test_read_start_line_beyond_eof(workspace: Path) -> None:
    tools = make_tools(workspace)
    data = ok(tools.execute("Read", {"path": "notes/a.md", "start_line": 100}))
    assert data["lines"] == []
    assert data["truncated"] is False


def test_read_rejects_directory_and_non_utf8(workspace: Path) -> None:
    tools = make_tools(workspace)
    err(tools.execute("Read", {"path": "notes"}), "not_regular_file")
    (workspace / "latin.txt").write_bytes(b"caf\xe9 latin-1\n")
    err(tools.execute("Read", {"path": "latin.txt"}), "not_utf8")


def test_read_path_normalization_keeps_target_inside(workspace: Path) -> None:
    tools = make_tools(workspace)
    data = ok(tools.execute("Read", {"path": "notes/../notes/a.md"}))
    assert data["path"] == "notes/a.md"
    assert data["lines"][0]["text"] == "first line"


# ---- Write happy paths ---------------------------------------------------------------


def test_write_happy_path_and_created_files(workspace: Path) -> None:
    tools = make_tools(workspace)
    data = ok(tools.execute("Write", {"path": "notes/summary.md", "content": "hello\n"}))
    assert data == {"path": "notes/summary.md", "bytes": 6}
    assert (workspace / "notes" / "summary.md").read_text(encoding="utf-8") == "hello\n"
    assert tools.created_files() == ("notes/summary.md",)
    data = ok(tools.execute("Write", {"path": "out_new.md", "content": ""}))
    assert data["bytes"] == 0
    assert tools.created_files() == ("notes/summary.md", "out_new.md")


def test_write_existing_target_preserved(workspace: Path) -> None:
    tools = make_tools(workspace)
    message = err(
        tools.execute("Write", {"path": "notes/a.md", "content": "overwritten!"}),
        "already_exists",
    )
    assert message
    assert (workspace / "notes" / "a.md").read_text(encoding="utf-8").startswith("first line")
    assert tools.created_files() == ()


def test_write_missing_parent(workspace: Path) -> None:
    tools = make_tools(workspace)
    err(tools.execute("Write", {"path": "missing/new.md", "content": "x"}), "not_found")
    err(tools.execute("Write", {"path": "notes/a.md/child.md", "content": "x"}), "not_a_directory")
    assert tools.created_files() == ()


def test_write_content_too_large_leaves_nothing(workspace: Path) -> None:
    tools = make_tools(workspace)
    before = sorted(p.name for p in (workspace / "notes").iterdir())
    oversized = "雪" * 90_000  # 90k chars pass the schema, 270k bytes do not
    err(
        tools.execute("Write", {"path": "notes/big.md", "content": oversized}),
        "content_too_large",
    )
    assert not (workspace / "notes" / "big.md").exists()
    assert sorted(p.name for p in (workspace / "notes").iterdir()) == before
    assert tools.created_files() == ()


def test_write_boundary_size_ok(workspace: Path) -> None:
    tools = make_tools(workspace)
    data = ok(tools.execute("Write", {"path": "boundary.md", "content": "x" * MAX_WRITE_BYTES}))
    assert data["bytes"] == MAX_WRITE_BYTES


def test_write_failure_cleans_temp_file(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_replace(src: object, dst: object) -> None:
        raise OSError("simulated mid-write failure")

    monkeypatch.setattr(os, "replace", fail_replace)
    tools = make_tools(workspace)
    err(tools.execute("Write", {"path": "notes/broken.md", "content": "data"}), "io_error")
    assert not (workspace / "notes" / "broken.md").exists()
    assert not list((workspace / "notes").glob(".snow-write-*"))
    assert tools.created_files() == ()


# ---- path-safety rejections -------------------------------------------------------------


def test_reject_absolute_paths_all_tools(workspace: Path) -> None:
    tools = make_tools(workspace)
    for params in [
        ("Read", {"path": "/etc/passwd"}),
        ("Write", {"path": "/tmp/escape.md", "content": "x"}),
        ("Glob", {"pattern": "/etc/*"}),
        ("Grep", {"query": "x", "pattern": "/etc/*"}),
    ]:
        err(tools.execute(params[0], params[1]), "path_not_allowed")


@pytest.mark.parametrize("path", ["../outside.md", "notes/../../outside.md", ".."])
def test_reject_parent_escape(workspace: Path, path: str) -> None:
    tools = make_tools(workspace)
    (workspace.parent / "outside.md").write_text("do not read\n", encoding="utf-8")
    err(tools.execute("Read", {"path": path}), "path_not_allowed")
    err(tools.execute("Write", {"path": path, "content": "x"}), "path_not_allowed")


def test_reject_symlink_file_escape(workspace: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("outside\n", encoding="utf-8")
    os.symlink(outside, workspace / "link.txt")
    tools = make_tools(workspace)
    err(tools.execute("Read", {"path": "link.txt"}), "path_not_allowed")
    err(tools.execute("Grep", {"query": "outside", "pattern": "link.txt"}), "path_not_allowed")
    err(tools.execute("Write", {"path": "link.txt", "content": "x"}), "path_not_allowed")
    # traversal neither lists nor follows file symlinks
    data = ok(tools.execute("Glob", {"pattern": "**/*"}))
    assert "link.txt" not in data["paths"]


def test_reject_symlink_dir_escape_and_traversal_no_follow(
    workspace: Path, tmp_path: Path
) -> None:
    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    (outside_dir / "secret.txt").write_text("delay outside\n", encoding="utf-8")
    os.symlink(outside_dir, workspace / "dirlink")
    tools = make_tools(workspace)
    err(tools.execute("Read", {"path": "dirlink/secret.txt"}), "path_not_allowed")
    data = ok(tools.execute("Glob", {"pattern": "**/*"}))
    assert not any(path.startswith("dirlink") for path in data["paths"])
    data = ok(tools.execute("Grep", {"query": "delay", "pattern": "**/*"}))
    assert all(not match["path"].startswith("dirlink") for match in data["matches"])


def test_symlink_to_sensitive_key_outside_workspace(workspace: Path, tmp_path: Path) -> None:
    key = tmp_path / "keys" / "model.key"
    key.parent.mkdir()
    key.write_text("sk-secret\n", encoding="utf-8")
    os.symlink(key, workspace / "k")
    tools = make_tools(workspace, sensitive=[key])
    err(tools.execute("Read", {"path": "k"}), "sensitive_path")


def test_symlink_to_sensitive_key_inside_workspace(workspace: Path) -> None:
    (workspace / "llm").mkdir()
    key = workspace / "llm" / "gpt.env"
    key.write_text("sk-test\n", encoding="utf-8")
    os.symlink(key, workspace / "keylink")
    tools = make_tools(workspace, sensitive=[key])
    err(tools.execute("Read", {"path": "keylink"}), "sensitive_path")
    err(tools.execute("Read", {"path": "llm/gpt.env"}), "sensitive_path")
    err(tools.execute("Grep", {"query": "sk-test", "pattern": "keylink"}), "sensitive_path")
    os.symlink(key, workspace / "keylink2")
    err(tools.execute("Write", {"path": "keylink2", "content": "x"}), "sensitive_path")


def test_special_file_fifo(workspace: Path) -> None:
    fifo = workspace / "pipe"
    try:
        os.mkfifo(fifo)
    except (AttributeError, OSError):  # pragma: no cover - platform dependent
        pytest.skip("mkfifo not available on this platform")
    tools = make_tools(workspace)
    err(tools.execute("Read", {"path": "pipe"}), "not_regular_file")
    err(tools.execute("Write", {"path": "pipe", "content": "x"}), "already_exists")
    data = ok(tools.execute("Glob", {"pattern": "**/*"}))
    assert "pipe" not in data["paths"]


# ---- sensitive skipping -----------------------------------------------------------------


def test_traversal_skips_git_env_and_configured_keys(workspace: Path) -> None:
    tools = make_tools(workspace)
    data = ok(tools.execute("Glob", {"pattern": "**/*"}))
    assert "notes/a.md" in data["paths"] and "unrelated.txt" in data["paths"]
    assert ".env" not in data["paths"]
    assert "secrets.env" not in data["paths"]
    assert ".git/config" not in data["paths"]
    data = ok(tools.execute("Grep", {"query": "SECRET", "pattern": "**/*"}))
    assert data["matches"] == []
    data = ok(tools.execute("Grep", {"query": "delay", "pattern": "**/*"}))
    assert {match["path"] for match in data["matches"]} == {
        "notes/a.md",
        "notes/b.md",
        "unrelated.txt",
    }


@pytest.mark.parametrize("path", [".env", "secrets.env", ".git/config"])
def test_direct_access_sensitive_errors(workspace: Path, path: str) -> None:
    tools = make_tools(workspace)
    message = err(tools.execute("Read", {"path": path}), "sensitive_path")
    assert message
    err(tools.execute("Grep", {"query": "SECRET", "pattern": path}), "sensitive_path")
    err(tools.execute("Write", {"path": path, "content": "x"}), "sensitive_path")
    if path == ".env":
        assert (workspace / ".env").read_text(encoding="utf-8") == "SECRET=1\n"


def test_configured_sensitive_dir_prefix_is_pruned(workspace: Path) -> None:
    (workspace / "private").mkdir()
    (workspace / "private" / "inner.txt").write_text("delay private\n", encoding="utf-8")
    tools = make_tools(workspace, sensitive=[workspace / "private"])
    data = ok(tools.execute("Glob", {"pattern": "**/*"}))
    assert not any(path.startswith("private") for path in data["paths"])
    err(tools.execute("Read", {"path": "private/inner.txt"}), "sensitive_path")
    err(tools.execute("Write", {"path": "private/new.txt", "content": "x"}), "sensitive_path")
    data = ok(tools.execute("Grep", {"query": "delay", "pattern": "**/*"}))
    assert all(not match["path"].startswith("private") for match in data["matches"])


# ---- truncation caps ---------------------------------------------------------------------


def test_glob_cap_truncated(workspace: Path) -> None:
    for index in range(MAX_GLOB_ENTRIES + 3):
        (workspace / f"gen-{index:04d}.txt").write_text("x\n", encoding="utf-8")
    tools = make_tools(workspace)
    data = ok(tools.execute("Glob", {"pattern": "*.txt"}))
    assert len(data["paths"]) == MAX_GLOB_ENTRIES
    assert data["truncated"] is True
    assert "note" in data


def test_grep_match_cap_truncated(workspace: Path) -> None:
    lines = [f"needle {i}\n" for i in range(MAX_GREP_MATCHES + 2)]
    (workspace / "many.txt").write_text("".join(lines), encoding="utf-8")
    tools = make_tools(workspace)
    data = ok(tools.execute("Grep", {"query": "needle", "pattern": "many.txt"}))
    assert len(data["matches"]) == MAX_GREP_MATCHES
    assert data["truncated"] is True
    assert "note" in data


def test_grep_per_file_scan_cap_truncated(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agent_tools, "MAX_GREP_SCAN_BYTES", 32)
    (workspace / "big.txt").write_text("needle early\n" + "y" * 200 + "\nneedle late\n")
    tools = make_tools(workspace)
    data = ok(tools.execute("Grep", {"query": "needle", "pattern": "big.txt"}))
    assert [m["text"] for m in data["matches"]] == ["needle early"]
    assert data["truncated"] is True
    assert "note" in data


def test_grep_total_scan_cap_truncated(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agent_tools, "MAX_GREP_TOTAL_SCAN_BYTES", 40)
    (workspace / "one.txt").write_text("hit one\n" + "a" * 30)
    (workspace / "two.txt").write_text("b" * 40 + "\nhit two\n")
    tools = make_tools(workspace)
    data = ok(tools.execute("Grep", {"query": "hit", "pattern": "*.txt"}))
    assert [m["path"] for m in data["matches"]] == ["one.txt"]
    assert data["truncated"] is True
    assert "note" in data


def test_read_line_cap_truncated(workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_tools, "MAX_READ_LINES", 3)
    (workspace / "lines.txt").write_text("".join(f"line {i}\n" for i in range(1, 6)))
    tools = make_tools(workspace)
    data = ok(tools.execute("Read", {"path": "lines.txt"}))
    assert [entry["line"] for entry in data["lines"]] == [1, 2, 3]
    assert data["truncated"] is True
    assert "note" in data


def test_read_byte_cap_truncated_and_clips(workspace: Path) -> None:
    long_line = "x" * 100_000
    (workspace / "wide.txt").write_text(
        "".join(f"{long_line}\n" for _ in range(10)), encoding="utf-8"
    )
    tools = make_tools(workspace)
    data = ok(tools.execute("Read", {"path": "wide.txt"}))
    assert data["truncated"] is True
    assert "note" in data
    returned_bytes = sum(len(entry["text"].encode("utf-8")) for entry in data["lines"])
    assert returned_bytes <= agent_tools.MAX_READ_BYTES
    assert data["lines"][-1]["text"].startswith("x")
    full = ok(tools.execute("Read", {"path": "wide.txt", "start_line": 4, "line_count": 1}))
    assert full["truncated"] is True


# ---- per-line cap and per-call skip budget -----------------------------------------------


def test_read_and_grep_line_cap_truncated(workspace: Path, monkeypatch) -> None:
    monkeypatch.setattr(agent_tools, "MAX_LINE_BYTES", 64)
    (workspace / "one-line.txt").write_text("needle" + "x" * 200, encoding="utf-8")
    tools = make_tools(workspace)
    data = ok(tools.execute("Read", {"path": "one-line.txt"}))
    assert [entry["line"] for entry in data["lines"]] == [1]
    assert len(data["lines"][0]["text"].encode("utf-8")) <= agent_tools.MAX_LINE_BYTES
    assert data["truncated"] is True
    assert "per-line limit" in data["note"]
    grep = ok(tools.execute("Grep", {"query": "needle", "pattern": "one-line.txt"}))
    assert [match["line"] for match in grep["matches"]] == [1]
    assert grep["truncated"] is True
    assert "per-line limit" in grep["note"]


def test_read_line_cap_preserves_line_numbering(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agent_tools, "MAX_LINE_BYTES", 64)
    (workspace / "mixed.txt").write_text(f"first\n{'y' * 100_000}\nlast\n", encoding="utf-8")
    tools = make_tools(workspace)
    data = ok(
        tools.execute("Read", {"path": "mixed.txt", "start_line": 3, "line_count": 1})
    )
    assert data["lines"] == [{"line": 3, "text": "last"}]
    assert data["truncated"] is False
    grep = ok(tools.execute("Grep", {"query": "last", "pattern": "mixed.txt"}))
    assert [match["line"] for match in grep["matches"]] == [3]


def test_read_skip_budget_returns_truncated_marker(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agent_tools, "MAX_READ_SKIP_BYTES", 64)
    (workspace / "many.txt").write_text(
        "".join(f"line {index}\n" for index in range(1, 40_001)), encoding="utf-8"
    )
    tools = make_tools(workspace)
    data = ok(tools.execute("Read", {"path": "many.txt", "start_line": 10_000_000}))
    assert data["lines"] == []
    assert data["truncated"] is True
    assert "per-call limit" in data["note"]


def test_read_and_grep_bounded_on_huge_single_line(workspace: Path) -> None:
    big = "needle" + "x" * (agent_tools.MAX_LINE_BYTES + 4096)
    (workspace / "huge.txt").write_text(big, encoding="utf-8")
    tools = make_tools(workspace)
    data = ok(tools.execute("Read", {"path": "huge.txt"}))
    returned = sum(len(entry["text"].encode("utf-8")) for entry in data["lines"])
    assert returned <= agent_tools.MAX_READ_BYTES
    assert data["truncated"] is True
    assert "note" in data
    grep = ok(tools.execute("Grep", {"query": "needle", "pattern": "huge.txt"}))
    assert [match["line"] for match in grep["matches"]] == [1]
    assert len(grep["matches"][0]["text"]) <= agent_tools.MAX_MATCH_TEXT_CHARS + 1
    assert grep["truncated"] is True
    assert "note" in grep


# ---- tool selection and parameter validation ---------------------------------------------


def test_unknown_tool(workspace: Path) -> None:
    tools = make_tools(workspace)
    err(tools.execute("Bash", {"command": "ls"}), "unknown_tool")
    err(tools.execute("glob", {"pattern": "*"}), "unknown_tool")  # names are exact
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
        ("Glob", {"pattern": "*.md", "flags": 1}),
        ("Grep", {"query": "x"}),
        ("Grep", {"pattern": "*.md"}),
        ("Grep", {"query": "", "pattern": "*.md"}),
        ("Grep", {"query": "x", "pattern": ""}),
        ("Grep", {"query": 5, "pattern": "*.md"}),
        ("Read", {}),
        ("Read", {"path": 3}),
        ("Read", {"path": "notes/a.md", "start_line": 0}),
        ("Read", {"path": "notes/a.md", "start_line": True}),
        ("Read", {"path": "notes/a.md", "start_line": "2"}),
        ("Read", {"path": "notes/a.md", "line_count": 0}),
        ("Read", {"path": "notes/a.md", "line_count": MAX_READ_LINES + 1}),
        ("Read", {"path": "notes/a.md", "unknown": 1}),
        ("Write", {"content": "x"}),
        ("Write", {"path": "new.md"}),
        ("Write", {"path": "new.md", "content": 9}),
        ("Write", {"path": "", "content": "x"}),
    ],
)
def test_invalid_params_rejected(
    workspace: Path, tool: str, params: dict[str, Any]
) -> None:
    result = make_tools(workspace).execute(tool, params)
    assert result["ok"] is False
    assert result["error"]["code"] == "invalid_params"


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
