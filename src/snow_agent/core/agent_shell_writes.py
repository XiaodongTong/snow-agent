"""Per-invocation write receipts. Never infer ownership from workspace activity.

Only the executing shell and its children get the private receipt path. Records
contain a target and its creation kind, never command text, arguments or output.
Unsupported programs can write without a receipt; expose that gap to callers.
"""

from __future__ import annotations

import contextlib
import os
import re
import shlex
import tempfile
from collections.abc import Callable
from contextvars import ContextVar
from pathlib import Path

from .agent_shell_readonly import is_readonly_shell
from .platform_fs import open_regular

# The executor copies its context into the worker. Invalid, denied and held
# calls never reach spawn and therefore cannot reserve another call's receipt.
write_observer: ContextVar[Callable[[ShellWrites], None] | None] = ContextVar(
    "write_observer", default=None
)
MAX_RECEIPT_BYTES = 1024 * 1024
MAX_TARGETS = 4096

# This hook runs in the child's Python, including Python fed on stdin. Do not
# replace an existing sitecustomize or leave our directory on sys.path.
_PYTHON = r'''
import os as _os, sys as _sys
def _install():
    directory = _os.path.dirname(__file__)
    receipt = _os.path.join(directory, "writes")
    root = @root@
    # Do not expose the instrumentation directory as a normal import root.
    if directory in _sys.path:
        _sys.path.remove(directory)
    # A new interpreter gets its own hook; a fork inherits this one.
    count = 0
    def record(event, args):
        nonlocal count
        try:
            if event == "open":
                path, mode, flags = args
                if not flags & (_os.O_TRUNC | _os.O_CREAT | _os.O_APPEND):
                    return
            elif event == "os.rename" and args[3] == -1:
                path = args[1]
            else:
                return
            if not isinstance(path, (str, bytes)) or count >= 4096:
                return
            path = _os.path.abspath(_os.fsdecode(path))
            if (path == receipt or
                _os.path.commonpath((root, path)) != root or
                path.startswith(directory + _os.sep)):
                return
            if event == "open" and not flags & (_os.O_WRONLY | _os.O_RDWR):
                return
            exists = _os.path.lexists(path)
            if event == "open" and exists and flags & _os.O_EXCL:
                return
            if event == "os.rename" and (
                args[2] != -1 or not _os.path.isfile(args[0]) or
                _os.path.abspath(_os.fsdecode(args[0])) == path
            ):
                return
            count += 1
            with open(receipt, "ab", buffering=0) as out:
                out.write((b"M" if exists else b"C") + path.encode("utf-8") + b"\0")
        except Exception:
            pass
    _sys.addaudithook(record)

_install()
_self = _sys.modules.pop("sitecustomize")
try:
    import sitecustomize
except ModuleNotFoundError as _error:
    if _error.name != "sitecustomize":
        raise
    _sys.modules["sitecustomize"] = _self
'''

# DEBUG sees simple commands as Bash executes them, after branches are
# chosen, and with the current cwd. Never eval shell text or expand arbitrary
# expressions. Only accept an unambiguous trailing target.
_BASH = r'''
__snow_note_write() {
    local __p=$1 __k=M
    [[ -n $__p && $__p != /dev/null ]] || return 0
    [[ $__p = /* ]] || __p=$PWD/$__p
    [[ -e $__p || -L $__p ]] || __k=C
    __snow_pending=$__k$__p
}
__snow_finish_write() {
    if [[ $1 == 0 && -n ${__snow_pending-} && ${__snow_count-0} -lt 4096 ]]; then
        builtin printf '%s\0' "$__snow_pending" 2>/dev/null >>@receipt@ || :
        __snow_count=$((${__snow_count-0}+1))
    fi
    __snow_pending=''
}
__snow_write_step() {
    __snow_finish_write "$2"
    local __s=$1 __p __v
    case "$__s" in
        *'<<'*$'\n'*)
            # The body is data even if it contains redirection operators.
            __s=${__s%%$'\n'*}
            case "$__s" in
                *' > '*'<<'*|*' >> '*'<<'*)
                    __s=${__s%%<<*}
                    __s=${__s%"${__s##*[! ]}"} ;;
                *'<<'*' > '*|*'<<'*' >> '*) ;;
                *) return 0 ;;
            esac ;;
        *$'\n'*) return 0 ;;
        "sh -c 'echo "*|"sh -c 'printf "*)
            case "$__s" in *'&'*|*'|'*|*';'*) return 0 ;; esac
            __s=${__s%\'} ;;
    esac
    case "$__s" in
        *' > '*|*' >> '*) __p=${__s##*> } ;;
        'cp '*|'mv '*|'touch '*|'tee '*|'sed -i '*) __p=${__s##* } ;;
        *) return 0 ;;
    esac
    case "$__p" in
        '"$'*'"')
            __v=${__p:2:${#__p}-3}
            case "$__v" in ''|[0-9]*|*[!a-zA-Z0-9_]*) return 0 ;; esac
            __p=${!__v-} ;;
        \'*\') __p=${__p:1:${#__p}-2} ;;
        \"*\") __p=${__p:1:${#__p}-2} ;;
        *' '*) return 0 ;;
    esac
    case "$__p" in
        *['"\$*?[]{}~|;&<>()`']*|*"'"*) return 0 ;;
    esac
    __snow_note_write "$__p"
}
__snow_pending=''
__snow_count=0
# Bash runs DEBUG once before the EXIT handler. Flush the last successful
# operation there too, without changing its exit status.
trap ':' EXIT
trap '__snow_write_step "$BASH_COMMAND" "$?"' DEBUG
'''

# A PowerShell command breakpoint observes each invocation in the pipeline,
# including a ForEach-Object body. It must not write to the success stream.
_POWERSHELL = r'''
$null = Set-PSBreakpoint -Command Set-Content,Add-Content,Out-File -Action {
    try {
        $line = $PSDebugContext.InvocationInfo.Statement
        $pattern = '^(?:Set-Content|Add-Content|Out-File)\s+' +
            '(?:(?:-NoNewline|-Encoding\s+\w+|-Path|-LiteralPath|-FilePath)\s+)*(\S+)'
        if ($line -match $pattern) {
            $p = $Matches[1].Trim([char]39,[char]34)
            if ($p -eq '$_.FullName') { $p = $_.FullName }
            $p = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($p)
            $k = if ([IO.File]::Exists($p)) { 'M' } else { 'C' }
            [IO.File]::AppendAllText(@receipt@, $k + $p + [char]0)
        }
    } catch {}
}
'''

_PYTHON_CMD = re.compile(
    r"(?<![.\w])(?:python(?:[23](?:\.\d+)?)?|pypy3?|py)(?:\.exe)?(?![.\w])", re.I
)
_SIMPLE = re.compile(r"""(?:echo|printf)\s+[^;&|<>$\x60\n]*>{1,2}\s*[\w./-]+\s*""")
_SHELL_WRITE = re.compile(
    r">|\b(?:cp|mv|touch|tee|sed\s+-i|set-content|add-content|out-file)\b", re.I
)


class ShellWrites:
    """A bounded stream consumed once at handoff and again at group exit."""

    def __init__(self) -> None:
        self.incomplete = True
        self._temp: tempfile.TemporaryDirectory | None = None
        self._offset = 0
        self._count = 0

    @staticmethod
    def single_output(arguments: dict) -> str | None:
        cmd = arguments.get("command")
        cwd = arguments.get("workdir") or "."
        if isinstance(cmd, str) and isinstance(cwd, str) and _SIMPLE.fullmatch(cmd.strip()):
            return os.path.join(cwd, cmd.rsplit(">", 1)[1].strip())
        return None

    def prepare(
        self, command: str, env: dict[str, str] | None, *, root: Path, bash: bool
    ) -> tuple[str, dict[str, str] | None]:
        python = _PYTHON_CMD.search(command)
        shell = _SHELL_WRITE.search(command)
        if not python and not shell:
            return command, env
        try:
            self._temp = tempfile.TemporaryDirectory(prefix="snow-writes-")
            directory = Path(self._temp.name)
            self._path = directory / "writes"
            self._path.touch(mode=0o600)
            if python:
                hook = _PYTHON.replace("@root@", ascii(str(root)))
                (directory / "sitecustomize.py").write_text(hook, encoding="utf-8")
                env = (os.environ if env is None else env).copy()
                old = env.get("PYTHONPATH")
                env["PYTHONPATH"] = str(directory) + (os.pathsep + old if old else "")
            if shell and bash and "trap " not in command and "set -x" not in command:
                command_prefix = _BASH.replace("@receipt@", shlex.quote(str(self._path)))
                self.incomplete = not _SIMPLE.fullmatch(command.strip())
                command = command_prefix + command
            elif shell and os.name == "nt":
                quoted = "'" + str(self._path).replace("'", "''") + "'"
                prefix = _POWERSHELL.replace("@receipt@", quoted)
                if len((prefix + command).encode("utf-16-le")) < 62_000:
                    command = prefix + command
        except OSError:
            self.incomplete = True
        return command, env

    def drain(self) -> list[tuple[str, str]]:
        if not self._temp:
            return []
        try:
            with os.fdopen(open_regular(self._path, os.O_RDONLY), "rb") as handle:
                handle.seek(self._offset)
                raw = handle.read(MAX_RECEIPT_BYTES + 1 - self._offset)
        except OSError:
            self.incomplete = True
            return []
        if self._offset + len(raw) > MAX_RECEIPT_BYTES:
            self.incomplete = True
        rows = raw.split(b"\0")[:-1]
        result = []
        for row in rows:
            self._offset += len(row) + 1
            if self._count >= MAX_TARGETS:
                self.incomplete = True
                break
            try:
                kind = {b"M": "modified", b"C": "created"}[row[:1]]
                result.append((row[1:].decode("utf-8"), kind))
                self._count += 1
            except (KeyError, UnicodeError):
                self.incomplete = True
        return result

    def close(self) -> None:
        if self._temp is not None:
            with contextlib.suppress(OSError):
                self._temp.cleanup()
            self._temp = None


def trace_writes(
    command: str, env: dict[str, str] | None, *, root: Path, bash: bool
) -> tuple[str, dict[str, str] | None]:
    observe = write_observer.get()
    if observe is None or is_readonly_shell(command):
        return command, env
    trace = ShellWrites()
    observe(trace)
    return trace.prepare(command, env, root=root, bash=bash)
