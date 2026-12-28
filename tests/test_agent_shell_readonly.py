"""Read-only classification of Bash commands for change attribution."""

from __future__ import annotations

import pytest

from snow_agent.core import agent_shell_readonly as classifier
from snow_agent.core.agent_shell_readonly import is_readonly_shell

READONLY = [
    "ls -la",
    "grep -rn \"old key\" src | head -20",
    "git status --short --branch",
    "git log --oneline -5",
    "git diff HEAD~1 -- src",
    "cat notes.txt 2>/dev/null",
    "cd packages/web && rg -n needle . 2>&1 | wc -l",
    "find . -name '*.py' -not -path './.venv/*'",
    "sed -n '120,160p' module.py",
    "sed -n '/^def main/,/^def other/p' module.py",
    "sed -n 's/old/new/p' module.py",
    "time git -C /repo status",
    "! grep -q needle file",
    "git branch -a",
    "git stash list",
    "ls # a comment\npwd",
    "test -f x && echo yes || echo no",
    "command -v rg",
    "env -i ls",
    "nice -n 5 ls",
    "/usr/bin/which python3",
    "sort -u names | uniq -c",
    "echo 'a#b' and a\\ b",
    "git log\n",
    "wc -l <<< 'text'",
    "head -5 < module.py",
    "sleep 1",
    "git worktree list",
    "",
]

OPAQUE = [
    "echo x > file",
    "python3 migrate.py",
    "git pull",
    "git checkout other-branch",
    "git stash pop",
    "git commit -m done",
    "sed -i s/old/new/g file",
    "sed s/old/new/g file",
    "sed -n 'w out' file",
    "sed -n 's/a/b/w out' file",
    "sed -n 's/a/b/ge' file",
    "sed -n '1e cmd' file",
    "sed -n '/a/w out' file",
    "sed -n 'wout' file",
    "sed -n 's/a/e/gp' file",
    "sed -n '/a/e cmd' file",
    "sed -n -l 5 'w out' file",
    "find . -name x -delete",
    "find . -exec rm {} \\;",
    "sort -o sorted names",
    "sort -T . names",
    "cat file | tee copy",
    "ls $(rm x)",
    "ls $HOME",
    "ls `pwd`",
    "ls; rm x",
    "ls && rm x",
    "ls &",
    "(ls)",
    "{ ls; }",
    "./script.sh",
    "*",
    "git -c alias.status='!x' status",
    "git diff --output=patch",
    "rg --pre ./expand pattern",
    "exec ls",
    "FOO=1 ls",
    "export FOO=1; ls",
    "tree -o listing",
    "file -C",
    "git worktree add ../other",
    "git reflog expire",
    "ls > out",
    "ls >> out",
    "ls <> out",
    "ls 2> err",
    "ls | xargs rm",
    "make",
    "npm test",
    "sh -c ls",
    "eval ls",
    "echo 'unterminated",
    'echo "unterminated',
    "ls \\",
    "python3 -c 'print(1)'",
    "ls\x00rm",
]


@pytest.mark.parametrize("command", READONLY)
def test_readonly_commands_open_no_observation(command: str, monkeypatch) -> None:
    monkeypatch.setattr(classifier, "WINDOWS", False)
    assert is_readonly_shell(command)


@pytest.mark.parametrize("command", OPAQUE)
def test_opaque_commands_are_observed(command: str) -> None:
    assert not is_readonly_shell(command)


@pytest.mark.parametrize("command", [None, 3, {"command": "ls"}, ["ls"]])
def test_only_a_command_string_can_be_readonly(command: object) -> None:
    assert not is_readonly_shell(command)


def test_powershell_classification(monkeypatch):
    monkeypatch.setattr(classifier, "WINDOWS", True)
    for command in (
        "Get-Content README.md | Select-String snow", "GET-CHILDITEM", "Test-Path src",
        "Get-Location", "git.exe status", "PYTHON.EXE --version", "fd.exe README",
    ):
        assert is_readonly_shell(command), command
    for command in (
        "Get-Content a > b", "Get-Location | Out-File log", "Set-Content x y",
        "Get-Content x | Tee-Object log", "fd -x rm", "python.exe setup.py",
    ):
        assert not is_readonly_shell(command), command
