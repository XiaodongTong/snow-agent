"""Whether a Bash command can only read the workspace.

This serves change attribution, not permissions. A command is read-only
here only when every simple command in it is a known read-only program
called without expansions, substitutions, background jobs or redirections
that could write. Other commands may need write tracking. An unknown command
is never evidence that a particular path belongs to this session.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from .platform_proc import WINDOWS

MAX_COMMAND_CHARS = 20_000

_OPERATORS = (
    "<<<", "&>>", "<<-", "&&", "||", "|&", ">>", "<<", "<>", ">|", ">&", "<&",
    "&>", ";;", "|", "&", ";", "<", ">", "(", ")", "\n",
)
_SEPARATORS = frozenset({"|", "||", "|&", "&&", ";", ";;", "\n"})
_REDIRECTIONS = frozenset(
    {"<", ">", ">>", "<>", ">|", "&>", "&>>", "<<<", "<<", "<<-", ">&", "<&"}
)
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_GLOB = re.compile(r"[*?\[]")
_FD = re.compile(r"\d+|-")
_NUMBER = re.compile(r"-\d")
# ``w file``, ``e command`` and the ``w``/``e`` flags of ``s``. Anything that may
# be one of them counts, so a pattern or replacement merely starting with the
# letter also makes the command opaque.
_SED_WRITE = re.compile(r"(?:^|[^A-Za-z])[wWeE](?!/)|/[0-9gpiImsM]*[we]")
_SED_FLAGS = frozenset({
    "-n", "--quiet", "--silent", "-E", "-r", "-s", "-u", "-z", "--posix", "--classic",
})
_GIT_GLOBAL = {"-C", "--no-pager", "--no-optional-locks", "--literal-pathspecs"}
# Subcommands that never write the working tree; those writing only refs or
# the index stay in, as those live below ``.git`` and are never observed.
_GIT_READ = frozenset({
    "status", "log", "diff", "show", "shortlog", "blame", "annotate", "whatchanged",
    "ls-files", "rev-parse", "rev-list", "describe", "cat-file", "grep", "merge-base",
    "name-rev", "ls-tree", "show-ref", "diff-tree", "range-diff", "patch-id",
    "count-objects", "verify-pack", "verify-commit", "for-each-ref", "show-index",
    "check-ignore", "check-attr", "check-ref-format", "var", "version", "help",
    "config", "branch", "tag", "remote", "stash", "worktree", "reflog",
})
_BROWSER_RUN_READONLY = frozenset({
    "open", "goto", "snapshot", "screenshot", "console", "network",
    "list", "tab-list", "tab-select", "pdf", "title", "url", "--help", "-h",
})
_BROWSER_RUN_SNOW_FLAGS = frozenset({"--isolated", "--json", "--help", "-h", "--no-input"})
_BROWSER_RUN_SNOW_VALUE_OPTS = frozenset({"--session", "--attach"})
_BROWSER_STATUS_FLAGS = frozenset({"--json", "--help", "-h", "--no-input"})


class _Opaque(Exception):
    """A construct that may write, or one this module does not understand."""


def _lex(command: str) -> list[tuple[str, str]] | None:
    """Split ``command`` into words and operators; ``None`` when quoted text never ends."""
    tokens: list[tuple[str, str]] = []
    word: list[str] | None = None

    def flush() -> None:
        nonlocal word
        if word is not None:
            tokens.append(("word", "".join(word)))
            word = None

    index, size = 0, len(command)
    while index < size:
        char = command[index]
        if char in " \t\r":
            flush()
            index += 1
            continue
        if char == "\\":
            if index + 1 >= size:
                return None
            if command[index + 1] != "\n":
                word = word if word is not None else []
                word.append(command[index + 1])
            index += 2
            continue
        if char in "'\"":
            word = word if word is not None else []
            index += 1
            while index < size and command[index] != char:
                current = command[index]
                if char == '"' and current == "\\" and command[index + 1 : index + 2]:
                    current = command[index + 1]
                    index += 1
                word.append(current)
                index += 1
            if index >= size:
                return None
            index += 1
            continue
        if char == "#" and word is None:
            newline = command.find("\n", index)
            index = size if newline < 0 else newline
            continue
        if char.isdigit() and word is None:
            end = index
            while end < size and command[end].isdigit():
                end += 1
            if command[end : end + 1] in ("<", ">"):
                flush()
                tokens.append(("fd", command[index:end]))
                index = end
                continue
        operator = next((op for op in _OPERATORS if command.startswith(op, index)), None)
        if operator is None:
            word = word if word is not None else []
            word.append(char)
            index += 1
        else:
            flush()
            tokens.append(("op", operator))
            index += len(operator)
    flush()
    return tokens


def _plain(args: list[str]) -> None:
    for arg in args:
        if arg.startswith((
            "--output", "--ext-diff", "--textconv", "--open-files-in-pager",
        )):
            raise _Opaque


def _refusing(*prefixes: str) -> Callable[[list[str]], None]:
    def check(args: list[str]) -> None:
        _plain(args)
        if any(arg.startswith(prefixes) for arg in args):
            raise _Opaque

    return check


def _sed(args: list[str]) -> None:
    _plain(args)
    script = None
    for arg in args:
        if not arg.startswith("-") or arg == "--":
            script = arg
            break
        if arg not in _SED_FLAGS:
            raise _Opaque
    quiet = {"-n", "--quiet", "--silent"} & set(args)
    if script is None or script == "--" or not quiet or _SED_WRITE.search(script):
        raise _Opaque


def _git(args: list[str]) -> None:
    _plain(args)
    while args and args[0] in _GIT_GLOBAL:
        args = args[2:] if args[0] == "-C" else args[1:]
    if not args:
        return
    subcommand, rest = args[0], args[1:]
    if subcommand.startswith("-") or subcommand not in _GIT_READ:
        raise _Opaque
    only = {"stash": ("list", "show", "-l"), "worktree": ("list",), "reflog": ("show",)}
    if subcommand in only and rest and rest[0] not in only[subcommand]:
        raise _Opaque
    if subcommand == "config" and any(
        a in ("-e", "--edit") or a.startswith("--rename") for a in rest
    ):
        raise _Opaque


def _unsafe_browser_output_arg(arg: str, next_arg: str | None) -> bool:
    if arg in ("-o", "--output") or arg.startswith("--output="):
        return True
    if arg == "--filename":
        return True if next_arg is None else (
            next_arg.startswith(("/", "~")) or ".." in next_arg.split("/")
        )
    if arg.startswith("--filename="):
        val = arg.split("=", 1)[1]
        return val.startswith(("/", "~")) or ".." in val.split("/")
    return False


def _snow(args: list[str]) -> None:
    if not args or args[0] != "browser":
        raise _Opaque
    rest = args[1:]
    if not rest or rest[0] in ("--help", "-h"):
        return
    sub, tail = rest[0], rest[1:]
    if sub == "status":
        if any(arg not in _BROWSER_STATUS_FLAGS for arg in tail):
            raise _Opaque
        return
    if sub != "run":
        raise _Opaque
    index = 0
    pw_args: list[str] = []
    while index < len(tail):
        tok = tail[index]
        if tok == "--":
            pw_args = tail[index + 1 :]
            break
        if tok in ("--help", "-h"):
            return
        if tok in _BROWSER_RUN_SNOW_FLAGS:
            index += 1
            continue
        if tok in _BROWSER_RUN_SNOW_VALUE_OPTS:
            if index + 1 >= len(tail):
                raise _Opaque
            index += 2
            continue
        if any(tok.startswith(opt + "=") for opt in _BROWSER_RUN_SNOW_VALUE_OPTS):
            index += 1
            continue
        if tok.startswith("-"):
            raise _Opaque
        pw_args = tail[index:]
        break
    if not pw_args:
        raise _Opaque
    pw_index = 0
    while pw_index < len(pw_args):
        tok = pw_args[pw_index]
        if tok in ("--help", "-h"):
            return
        if tok in ("-s", "--session"):
            if pw_index + 1 >= len(pw_args):
                raise _Opaque
            pw_index += 2
            continue
        if tok.startswith(("-s=", "--session=")):
            pw_index += 1
            continue
        break
    if pw_index >= len(pw_args):
        raise _Opaque
    if pw_args[pw_index] not in _BROWSER_RUN_READONLY:
        raise _Opaque
    pw_rest = pw_args[pw_index + 1 :]
    for i, arg in enumerate(pw_rest):
        nxt = pw_rest[i + 1] if i + 1 < len(pw_rest) else None
        if _unsafe_browser_output_arg(arg, nxt):
            raise _Opaque


_PLAIN_PROGRAMS = (
    "ls eza exa lsd pwd echo printf cat head tail tac nl rev wc stat du df which type"
    " whereis whoami id uname hostname nproc free uptime printenv true false test : cd"
    " pushd popd exit return break continue sleep jobs wait ps pgrep basename dirname"
    " realpath readlink uniq cut tr paste join comm cmp diff cksum md5 md5sum sha1sum"
    " sha224sum sha256sum sha384sum sha512sum shasum strings od hexdump iconv seq fold"
    " fmt expand unexpand column grep egrep fgrep zgrep zcat jq ag ack"
).split()
_PROGRAMS: dict[str, Callable[[list[str]], None]] = dict.fromkeys(_PLAIN_PROGRAMS, _plain)
_PROGRAMS.update({
    "find": _refusing("-delete", "-exec", "-ok", "-fprint", "-fls"),
    "rg": _refusing("--pre", "--hostname-bin"),
    "sort": _refusing("-o", "-T", "-Z", "--output", "--temporary-directory", "--compress-program"),
    "tree": _refusing("-o"),
    "base64": _refusing("-o"),
    "file": _refusing("-C", "--compile"),
    "date": _refusing("-s", "-a", "--set", "--adjust"),
    "sed": _sed,
    "git": _git,
    "snow": _snow,
    "snow-agent": _snow,
})


def _unwrap(words: list[str]) -> list[str]:
    """Drop ``!``, ``command``, ``env``, ``nice`` and ``time`` in front of a command."""
    while words:
        head, rest = words[0], words[1:]
        if head in ("!", "builtin"):
            words = rest
        elif head == "command":
            if rest[:1] in (["-v"], ["-V"]):
                return []
            words = rest[1:] if rest[:1] == ["-p"] else rest
        elif head == "env":
            while rest and rest[0] in ("-i", "--ignore-environment", "-0", "--null"):
                rest = rest[1:]
            if rest and (rest[0].startswith("-") or _ASSIGNMENT.match(rest[0])):
                raise _Opaque
            words = rest
        elif head == "nice":
            if rest[:1] == ["-n"]:
                rest = rest[2:]
            elif rest and (rest[0].startswith("--adjustment=") or _NUMBER.match(rest[0])):
                rest = rest[1:]
            words = rest
        elif head == "time":
            if rest and rest[0].startswith("-"):
                raise _Opaque
            words = rest
        else:
            break
    return words


def _check_words(words: list[str]) -> None:
    if not words:
        return
    if _ASSIGNMENT.match(words[0]):
        raise _Opaque
    words = _unwrap(words)
    if not words:
        return
    if _ASSIGNMENT.match(words[0]):
        raise _Opaque
    program, args = words[0], words[1:]
    if "/" in program:
        if not program.startswith("/"):
            raise _Opaque
        program = program.rsplit("/", 1)[-1]
    if _GLOB.search(program):
        raise _Opaque
    if WINDOWS:
        program = program.casefold().removesuffix(".exe")
        if program in {"get-content", "get-childitem", "select-string", "get-location",
                       "test-path", "where-object"}:
            return
        if program == "python" and args in (["--version"], ["-V"]):
            return
        if program == "fd":
            return _refusing("-x", "-X", "--exec", "--exec-batch")(args)
    check = _PROGRAMS.get(program)
    if check is None:
        raise _Opaque
    check(args)


def _check_redirect(tokens: list[tuple[str, str]], index: int) -> int:
    """Check the redirection operator at ``index``; return the index after its target."""
    operator = tokens[index][1]
    index += 1
    if index >= len(tokens) or tokens[index][0] != "word":
        raise _Opaque
    target = tokens[index][1]
    if operator in (">", ">>", ">|", "&>", "&>>"):
        if target != "/dev/null":
            raise _Opaque
    elif operator == "<>":
        raise _Opaque
    elif operator in (">&", "<&") and not (_FD.fullmatch(target) or target == "/dev/null"):
        raise _Opaque
    return index + 1


def _check_command(tokens: list[tuple[str, str]], index: int) -> int:
    """Check one simple command starting at ``index``; return the index after it."""
    words: list[str] = []
    while index < len(tokens):
        kind, value = tokens[index]
        if kind == "word":
            words.append(value)
            index += 1
        elif kind == "fd":
            index = _check_redirect(tokens, index + 1)
        elif value in _REDIRECTIONS:
            index = _check_redirect(tokens, index)
        else:
            break
    if index < len(tokens) and tokens[index][1] not in _SEPARATORS:
        raise _Opaque  # & ( )
    _check_words(words)
    return index + 1


def is_readonly_shell(command: object) -> bool:
    """Whether a shell command is known to leave workspace files unchanged."""
    if not isinstance(command, str) or len(command) > MAX_COMMAND_CHARS:
        return False
    if "$" in command or "`" in command or "\x00" in command:
        return False
    if WINDOWS and any(ch in command for ch in ">{}"):
        return False
    tokens = _lex(command)
    if tokens is None:
        return False
    try:
        index = 0
        while index < len(tokens):
            index = _check_command(tokens, index)
    except _Opaque:
        return False
    return True
