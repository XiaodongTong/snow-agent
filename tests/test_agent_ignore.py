"""Unit tests for the ignore rules behind the built-in agent's file discovery.

Glob and Grep list files the way ``git status`` sees them: each directory's
``.gitignore`` governs its subtree, deeper files win over shallower ones, the
``.gitignore`` files between the repository root and the workspace and
``.git/info/exclude`` apply when the workspace lies inside a repository, and
no ``git`` process is involved. The rule table was compared case by case with
real ``git check-ignore``; the cases below pin that behaviour.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from snow_agent.core import agent_ignore
from snow_agent.core.agent_ignore import glob_regex, iter_files

#: ``(rule, files it excludes, files it keeps)``; every named file is created.
RULE_CASES: list[tuple[str, set[str], set[str]]] = [
    ("*.log", {"a.log", "notes/b.log"}, {"a.txt", "notes/b.txt"}),
    ("build", {"build/x.o", "sub/build/y.o"}, {"keep.txt"}),
    ("build/", {"build/x.o", "sub/build/y.o"}, {"build.md", "keep.txt"}),
    ("/top.txt", {"top.txt"}, {"sub/top.txt"}),
    ("notes/*.md", {"notes/b.md"}, {"notes/b.txt", "notes/deep/c.md"}),
    ("**/deep", {"deep/x.txt", "a/deep/y.txt"}, {"deep.txt"}),
    ("docs/**", {"docs/a/b.txt", "docs/c.txt"}, {"docs.txt"}),
    ("a/**/b.txt", {"a/b.txt", "a/x/y/b.txt"}, {"a/b/c.txt"}),
    ("*.tmp\n!keep.tmp", {"drop.tmp"}, {"keep.tmp"}),
    ("*.py\n!keep_*.py\nkeep_never.py", {"drop.py", "keep_never.py"}, {"keep_me.py"}),
    ("# a comment\n\n   \n*.h", {"a.h"}, {"a.c"}),
    ("\\!bang.txt", {"!bang.txt"}, {"bang.txt"}),
    ("debug?.log", {"debug0.log"}, {"debug.log", "debug00.log"}),
    ("*.[oa]", {"a.o", "b.a"}, {"a.c"}),
    ("*.[!oa]", {"a.c"}, {"a.o", "b.a"}),
    ("a/*.txt", {"a/x.txt"}, {"a/deep/y.txt", "x.txt"}),
]


def _tree(root: Path, *paths: str) -> Path:
    for path in paths:
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x\n", encoding="utf-8")
    return root


def _names(root: Path, **options: bool) -> set[str]:
    return {"/".join(parts) for _path, parts in iter_files(root, root, **options)}


@pytest.mark.parametrize("rule,ignored,kept", RULE_CASES)
def test_rule_table(tmp_path: Path, rule: str, ignored: set[str], kept: set[str]) -> None:
    _tree(tmp_path, *ignored, *kept)
    (tmp_path / ".gitignore").write_text(rule + "\n", encoding="utf-8")
    assert _names(tmp_path) == kept


def test_a_directory_that_is_excluded_cannot_be_reincluded(tmp_path: Path) -> None:
    """gitignore(5): a file is not re-included when its parent is excluded."""
    _tree(tmp_path, "build/keep.txt")
    (tmp_path / ".gitignore").write_text("build/\n!build/keep.txt\n", encoding="utf-8")
    assert _names(tmp_path) == set()


def test_deeper_ignore_files_win_over_shallower_ones(tmp_path: Path) -> None:
    _tree(tmp_path, "a.log", "sub/b.log", "sub/c.log")
    (tmp_path / ".gitignore").write_text("*.log\n", encoding="utf-8")
    (tmp_path / "sub" / ".gitignore").write_text("!*.log\nc.log\n", encoding="utf-8")
    assert _names(tmp_path) == {"sub/b.log"}


def test_repository_rules_above_the_workspace_apply(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    workspace = _tree(repo / "pkg", "a.txt", "b.log", "c.bin", "d.cache", "deep/e.cache")
    (repo / ".git" / "info").mkdir(parents=True)
    (repo / ".gitignore").write_text("*.log\n", encoding="utf-8")
    (repo / ".git" / "info" / "exclude").write_text("*.bin\n", encoding="utf-8")
    assert _names(workspace) == {"a.txt", "d.cache", "deep/e.cache"}
    # a rule anchored in an ancestor file is matched from the repository root
    (repo / ".gitignore").write_text("/pkg/*.cache\n", encoding="utf-8")
    assert _names(workspace) == {"a.txt", "b.log", "deep/e.cache"}  # *.bin still excluded


def test_outside_a_repository_only_workspace_rules_apply(tmp_path: Path) -> None:
    outer = tmp_path / "outer"
    workspace = _tree(outer / "ws", "a.txt", "b.log")
    (outer / ".gitignore").write_text("*.log\n", encoding="utf-8")
    assert _names(workspace) == {"a.txt", "b.log"}
    (workspace / ".gitignore").write_text("*.log\n", encoding="utf-8")
    assert _names(workspace) == {"a.txt"}


def test_hidden_entries_are_skipped_unless_asked_and_git_is_never_entered(
    tmp_path: Path,
) -> None:
    _tree(
        tmp_path,
        "a.txt",
        "notes/b.md",
        ".env",
        ".config/app.ini",
        ".git/config",
        ".git/refs/heads/main",
    )
    assert _names(tmp_path) == {"a.txt", "notes/b.md"}
    assert _names(tmp_path, hidden=True) == {
        "a.txt",
        "notes/b.md",
        ".env",
        ".config/app.ini",
    }
    # naming .git as the directory to list yields nothing either
    assert _names(tmp_path / ".git", hidden=True) == set()


def test_symlinked_directories_are_walked_and_loops_terminate(tmp_path: Path) -> None:
    outside = _tree(tmp_path / "outside", "x.txt")
    workspace = _tree(tmp_path / "ws", "a.txt")
    os.symlink(outside, workspace / "link")
    os.symlink(workspace, workspace / "loop")  # points back at the workspace
    os.symlink(workspace / "link", outside / "back")  # and out of it again
    assert _names(workspace) == {"a.txt", "link/x.txt"}


def test_unreadable_directories_and_oversized_ignore_files_are_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tree(tmp_path, "a.txt", "locked/b.txt")
    if os.name == "nt" or os.geteuid() == 0:
        scan = os.scandir

        def guarded_scan(path):
            if Path(path).name == "locked":
                raise PermissionError
            return scan(path)

        with monkeypatch.context() as patch:
            patch.setattr(os, "scandir", guarded_scan)
            assert _names(tmp_path) == {"a.txt"}
    else:
        (tmp_path / "locked").chmod(0o000)
        assert _names(tmp_path) == {"a.txt"}
        (tmp_path / "locked").chmod(0o755)
    (tmp_path / ".gitignore").write_text("*.txt\n", encoding="utf-8")
    assert _names(tmp_path) == set()
    # an ignore file above the size limit is skipped like an unreadable one
    monkeypatch.setattr(agent_ignore, "MAX_IGNORE_FILE_BYTES", len("*.txt\n") - 1)
    assert _names(tmp_path) == {"a.txt", "locked/b.txt"}


def test_a_rule_naming_a_missing_file_or_directory_ignores_nothing(tmp_path: Path) -> None:
    _tree(tmp_path, "a.txt")
    (tmp_path / ".gitignore").write_text("gone.txt\ngone/\n", encoding="utf-8")
    assert _names(tmp_path) == {"a.txt"}


# ---- glob patterns -------------------------------------------------------------------

GLOB_CASES: list[tuple[str, str, bool]] = [
    ("*.md", "a.md", True),
    ("*.md", "notes/a.md", False),
    ("**/*.md", "a.md", True),
    ("**/*.md", "notes/a.md", True),
    ("**/*.md", "notes/deep/a.md", True),
    ("notes/**/a.md", "notes/a.md", True),
    ("notes/**/a.md", "notes/x/y/a.md", True),
    ("notes/**/a.md", "x/notes/a.md", False),
    ("src/**", "src/a/b.ts", True),
    ("src/**", "other/a.ts", False),
    ("?.md", "a.md", True),
    ("?.md", "ab.md", False),
    ("src/*.{ts,tsx}", "src/a.tsx", True),
    ("src/*.{ts,tsx}", "src/x/y.ts", False),
    ("src/**/*.{ts,tsx}", "src/x/y.ts", True),
    ("{a,b/{c,d}}/x.txt", "b/d/x.txt", True),
    ("{a,b/{c,d}}/x.txt", "b/x.txt", False),
    ("notes/[ab].md", "notes/a.md", True),
    ("notes/[ab].md", "notes/c.md", False),
    ("notes/[!ab].md", "notes/c.md", True),
    ("notes/[!ab].md", "notes/a.md", False),
    ("a.b", "axb", False),
    ("a\\*b", "a*b", True),
    ("a\\*b", "axb", False),
    ("**", "a/b/c", True),
]


@pytest.mark.parametrize("pattern,path,matches", GLOB_CASES)
def test_glob_regex(pattern: str, path: str, matches: bool) -> None:
    assert bool(glob_regex(pattern).fullmatch(path)) is matches
