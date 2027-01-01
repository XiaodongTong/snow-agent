"""Bash execution tool for the built-in agent loop.

Implements the ``Bash`` workspace tool as one :class:`BashTool` instance
bound to a workspace root. The tool runs one command with the workspace (or
the ``workdir`` the call names) as cwd in its own process group
(``start_new_session=True``), non-interactively (``stdin`` is DEVNULL) with
the inherited environment. POSIX runs Bash or sh. Windows runs PowerShell
in a Job Object and uses PeekNamedPipe to check for output. stdout and stderr are
drained concurrently by reader threads over ``os.dup`` copies of the raw
fds with ``select`` and a stop flag, so no output volume on either stream
can deadlock the call; each reader owns only its duplicate descriptor, the
original fds stay owned by the ``Popen`` io wrappers and are closed
exactly once by the worker thread when the call ends - even if a reader
thread is still alive, it holds only its copy.

On completion, foreground and background commands clean up their process
group with SIGTERM, then SIGKILL after a short grace. If the shell exits
leaving children in the group, the final result reports the cleanup.
An already-empty group returns without any delay. Known limitation: a process
that escaped the group with ``setsid`` cannot be killed this way; if it
still holds an output pipe, the drains stop via their stop flag and the
call still returns bounded.

:meth:`BashTool.interrupt` may be called from the event-loop thread while
``execute`` runs on a worker thread; the hand-off is guarded by a lock plus
a pending flag, so an interrupt arriving while the command is still starting
is never lost. An interrupt while idle is a no-op and never affects a later
command. The one window not covered is an interrupt decided before
``execute`` even starts (the caller checks its own cancel flag before each
tool execution).

The result is always an ``ok`` envelope: non-zero exit codes, signal kills,
timeouts and oversized output are data of the ``ok`` result - only an
unexpected operating-system failure yields ``ok: False``. ``exit_code -N``
means the command was killed by signal N. Logging stays in the caller
(``WorkspaceTools.execute``) and records the tool name and ok flag only -
never the command text or its output.

Result ``data`` shape::

    {"exit_code": int, "stdout": str, "stderr": str,
     "timed_out": bool, "truncated": bool, "note"?: str}

``background: true`` only shortens the foreground wait to
``BACKGROUND_HANDOFF_SECONDS`` before the same hand-off to the background
that a timed-out foreground wait performs.

Truncation keeps the head and the true tail of each stream (the tail ring
holds 3/4 of the stream buffer) and marks the skipped middle inline;
envelope-budget clipping preserves streams within half the usable budget
and shares the remaining serialized bytes between larger streams' heads
and tails. Contiguous output with little or no spill past the head buffer
is split in half before clipping so its final lines survive.

Caps (module constants):

- ``MAX_BASH_COMMAND_CHARS`` characters per command
- ``MIN_BASH_TIMEOUT_SECONDS`` / ``DEFAULT_BASH_TIMEOUT_SECONDS`` /
  ``MAX_BASH_TIMEOUT_SECONDS`` timeout range (1 / 30 / 600)
- ``MAX_BASH_HEAD_BYTES`` / ``MAX_BASH_TAIL_BYTES`` head and ring-tail
  segments buffered per output stream (64 KiB / 192 KiB); the middle is
  skipped and counted, ``MAX_BASH_STREAM_BYTES`` is their 256 KiB sum
- ``MAX_BASH_ENVELOPE_BYTES`` serialized result-envelope budget (60 KiB,
  below the agent loop's 64 KiB tool-result bound so the loop never
  re-truncates a Bash result)
"""

from __future__ import annotations

import contextlib
import copy
import os
import select
import shutil
import stat
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import platform_proc as pp
from .agent_background import (
    MAX_BASH_HARD_TIMEOUT_SECONDS as MAX_BASH_HARD_TIMEOUT_SECONDS,
)
from .agent_background import (
    BackgroundCommandManager,
)
from .agent_shell_writes import trace_writes
from .agent_tool_cancel import tool_cancelled
from .agent_tool_results import serialized_bytes

# Allow multiline scripts while leaving room for the PowerShell wrapper
# and quoting in a 32,767 UTF-16 unit Windows command line.
MAX_BASH_COMMAND_CHARS = 15 * 1024
#: Foreground wait seconds applied when the model omits ``timeout``.
DEFAULT_BASH_TIMEOUT_SECONDS = 30
#: Smallest accepted ``timeout`` value.
MIN_BASH_TIMEOUT_SECONDS = 1
#: Largest accepted ``timeout`` value.
MAX_BASH_TIMEOUT_SECONDS = 600
#: First bytes of each output stream kept verbatim before skipping starts.
MAX_BASH_HEAD_BYTES = 64 * 1024
#: Last bytes of each output stream kept verbatim (3/4 of the stream cap).
MAX_BASH_TAIL_BYTES = 192 * 1024
#: Raw bytes buffered per output stream (head + tail); the middle is skipped.
MAX_BASH_STREAM_BYTES = MAX_BASH_HEAD_BYTES + MAX_BASH_TAIL_BYTES
#: Serialized envelope budget; comfortably below the loop's 64 KiB bound.
MAX_BASH_ENVELOPE_BYTES = 60 * 1024

#: Clipping margin kept below the envelope budget for truncation markers.
_ENVELOPE_MARGIN = 512
#: Seconds between SIGTERM and SIGKILL on the timeout path.
_TERM_GRACE_SECONDS = 1.0
#: Seconds between SIGTERM and SIGKILL on the interrupt path.
_INTERRUPT_GRACE_SECONDS = 0.5
#: Seconds a drain waits for readable data before re-checking the stop flag.
_POLL_SECONDS = 0.05
#: Seconds allowed for reader threads to exit once EOF or the stop flag hit.
_READER_JOIN_SECONDS = 0.5
#: Bytes per read in the stream drainers.
_CHUNK_BYTES = 64 * 1024
#: Marker between the kept head and tail when middle bytes were skipped.
_SKIPPED_MARK = "\n[... {skipped} bytes of output skipped ...]\n"
#: Marker between head and tail when only the envelope budget clipped them.
_BUDGET_MARK = "\n[... output truncated to fit the result budget ...]\n"

#: Seconds a command runs in the foreground before ``background: true`` hands
#: it off; long enough for a command that fails at once to report its exit.
BACKGROUND_HANDOFF_SECONDS = 1

_OUTPUT_HELP = (
    " Returns stdout and stderr. Foreground results omit exit code 0 and show"
    " nonzero codes as 'Exit code: N' (negative for signals). A background handoff"
    " has no final exit code yet. Large outputs keep the head and tail."
)

_PROCESS_GROUP_HELP = (
    " When the shell exits, remaining children in its process group are terminated,"
    " even with nohup or &. For managed background work, run the program directly"
    " with background: true and no trailing &. A process detached with setsid is"
    " outside Snow's process group and must be managed separately."
)

if pp.WINDOWS:
    _PROCESS_GROUP_HELP = " " + pp.POWERSHELL_HINT + " Snow cleans up the entire process tree."

BASH_SCHEMA: dict[str, Any] = {
    "type": "function",
    "name": "Bash",
    "description": (
        ("Run a non-interactive PowerShell command with inherited" if pp.WINDOWS else
         "Run a non-interactive shell command (/bin/bash -c or sh) with inherited")
        + " environment and closed stdin."
        + _OUTPUT_HELP
        + " Commands still running at timeout continue in the background."
        " Snow automatically notifies you of the final result without polling."
        " The 24-hour runtime limit includes foreground and background time."
        + _PROCESS_GROUP_HELP
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "minLength": 1,
                "maxLength": MAX_BASH_COMMAND_CHARS,
                "description": (
                    "The shell command text; runs with the workspace as cwd"
                    " unless 'workdir' is given."
                    f" Maximum {MAX_BASH_COMMAND_CHARS} characters including inline scripts."
                ),
            },
            "workdir": {
                "type": "string",
                "minLength": 1,
                "maxLength": 4096,
                "description": (
                    "Working directory to execute the command in"
                    " (workspace-relative or absolute); defaults to the"
                    " workspace."
                ),
            },
            "timeout": {
                "type": "integer",
                "minimum": MIN_BASH_TIMEOUT_SECONDS,
                "maximum": MAX_BASH_TIMEOUT_SECONDS,
                "description": (
                    "Foreground wait seconds before handing a still-running"
                    " command off to the background (default"
                    f" {DEFAULT_BASH_TIMEOUT_SECONDS}, range"
                    f" {MIN_BASH_TIMEOUT_SECONDS}-{MAX_BASH_TIMEOUT_SECONDS})."
                    " Commands exceeding this wait continue running in the"
                    " background up to the 24-hour hard limit."
                ),
            },
            "background": {
                "type": "boolean",
                "description": (
                    "Hand off to the background after at most one second (default false)."
                ),
            },
        },
        "required": ["command"],
        "additionalProperties": False,
    },
}


@dataclass(frozen=True)
class RunBashLimits:
    """Per-command limits for the main conversation of a non-interactive run."""

    default: int
    maximum: int

    @classmethod
    def from_env(cls) -> RunBashLimits:
        def seconds(name: str) -> int:
            try:
                ms = int(os.environ.get(name, "0"))
            except ValueError:
                return 0
            return (ms + 999) // 1000 if 0 < ms <= 2**53 - 1 else 0

        default = max(600, seconds("BASH_DEFAULT_TIMEOUT_MS"))
        return cls(default, max(7200, default, seconds("BASH_MAX_TIMEOUT_MS")))

    def schema(self) -> dict[str, Any]:
        schema = copy.deepcopy(BASH_SCHEMA)
        schema["description"] = (
            "Run a non-interactive shell command with closed stdin."
            + _OUTPUT_HELP
            + " Commands still running after the foreground wait continue in the background."
            " Snow waits for results automatically. Use TaskStop for unneeded commands."
            + _PROCESS_GROUP_HELP
        )
        properties = schema["parameters"]["properties"]
        properties["timeout"]["description"] = (
            f"Foreground wait in seconds (default {DEFAULT_BASH_TIMEOUT_SECONDS},"
            f" range {MIN_BASH_TIMEOUT_SECONDS}-{MAX_BASH_TIMEOUT_SECONDS})."
            " Use background_timeout for long tests and builds."
        )
        properties["background_timeout"] = {
            "type": "integer",
            "minimum": 1,
            "maximum": self.maximum,
            "description": (
                f"Seconds allowed from background handoff (default {self.default},"
                f" maximum {self.maximum}). Applies to both automatic and requested"
                " handoffs. On expiry Snow stops the process group and reports the timeout."
            ),
        }
        return schema


class _ShellFailure(Exception):
    """Internal signal carrying a tool-level error code and a safe message."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class _StreamBuffer:
    """Head-plus-ring-tail accumulator for one output stream.

    Keeps the first ``head_cap`` bytes and, as a ring of chunks, the last
    ``tail_cap`` bytes of arbitrarily large output; the middle is never
    buffered and ``dropped`` counts exactly the bytes missing between the
    two kept segments. The ring guarantees the kept tail is the true end
    of the output, where test failures and summaries live.
    """

    __slots__ = ("_head", "_lock", "_tail", "_tail_len", "head_cap", "tail_cap", "total")

    def __init__(self, head_cap: int, tail_cap: int) -> None:
        self.head_cap = head_cap
        self.tail_cap = tail_cap
        self._lock = threading.Lock()
        self._head = bytearray()
        self._tail: deque[bytes] = deque()
        self._tail_len = 0
        self.total = 0

    def append(self, chunk: bytes) -> None:
        with self._lock:
            self.total += len(chunk)
            if len(self._head) < self.head_cap:
                room = self.head_cap - len(self._head)
                self._head += chunk[:room]
                chunk = chunk[room:]
            if chunk:
                self._tail.append(chunk)
                self._tail_len += len(chunk)
                while self._tail_len > self.tail_cap:
                    oldest = self._tail.popleft()
                    self._tail_len -= len(oldest)

    @property
    def dropped(self) -> int:
        """Bytes discarded between the kept head and tail segments."""
        with self._lock:
            return max(self.total - len(self._head) - self._tail_len, 0)

    def snapshot(self) -> tuple[str, str, int]:
        """Thread-safe decoded ``(head, tail, skipped)`` snapshot."""
        with self._lock:
            head_bytes = bytes(self._head)
            tail_bytes = b"".join(self._tail)
            dropped = max(self.total - len(head_bytes) - self._tail_len, 0)

        def decode(data: bytes) -> str:
            text = data.decode("utf-8", errors="replace")
            return text.replace("\r\n", "\n") if pp.WINDOWS else text

        if dropped != 0:
            head = decode(head_bytes)
            tail = decode(tail_bytes)
            return head, tail, dropped
        text = decode(head_bytes + tail_bytes)
        used = 0
        for index, char in enumerate(text):
            width = len(char.encode("utf-8"))
            if used + width > len(head_bytes):
                return text[:index], text[index:], 0
            used += width
        return text, "", 0

    def segments(self) -> tuple[str, str]:
        """Decoded (head, tail) texts.

        With ``dropped == 0`` the head and tail are contiguous, so they are
        decoded as one block and then split on a character boundary at the
        byte junction: a multi-byte character straddling the junction stays
        whole and falls entire into the tail segment instead of decaying
        into two replacement markers. With bytes skipped in between, the
        segments are unrelated and decode separately.
        """
        head, tail, _dropped = self.snapshot()
        return head, tail


class _StreamText:
    """The head/tail text segments of one stream plus its skipped-byte count."""

    __slots__ = ("clipped", "head", "skipped", "tail")

    def __init__(self, head: str, tail: str, skipped: int) -> None:
        self.head = head
        self.tail = tail
        self.skipped = skipped
        self.clipped = False

    def text(self) -> str:
        """The assembled stream text with the truncation marker in the middle."""
        if self.skipped > 0:
            return self.head + _SKIPPED_MARK.format(skipped=self.skipped) + self.tail
        if self.clipped:
            return self.head + _BUDGET_MARK + self.tail
        return self.head + self.tail


def _drain(fd: int, buffer: _StreamBuffer, stop: threading.Event) -> None:
    """Read one duplicated output fd to EOF or ``stop``; this thread owns the dup.

    ``select`` with a short timeout keeps the loop responsive to the stop
    flag, so a ``setsid``-escaped process holding the pipe cannot block
    the call past the bounded joins; only this thread ever closes the
    duplicated descriptor. The original fd stays owned by the ``Popen``
    wrapper, so a duplicated number can never be closed twice.
    """
    try:
        while not stop.is_set():
            size = _CHUNK_BYTES
            if pp.WINDOWS:
                size = min(size, pp.pipe_available(fd))
                if not size:
                    stop.wait(_POLL_SECONDS)
                    continue
            elif not select.select([fd], [], [], _POLL_SECONDS)[0]:
                continue
            chunk = os.read(fd, size)
            if not chunk:
                return
            buffer.append(chunk)
    except OSError:
        return
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def _text_cost(text: str) -> int:
    """JSON bytes contributed by text inside an already quoted string."""
    return serialized_bytes(text) - 2


def _fit_segment(text: str, budget: int, *, tail: bool) -> str:
    """Fit a prefix or suffix in serialized bytes, preferring whole tail lines."""
    low, high = 0, min(len(text), budget)
    while low < high:
        count = (low + high + 1) // 2
        if _text_cost(text[-count:] if tail else text[:count]) <= budget:
            low = count
        else:
            high = count - 1
    if not tail:
        return text[:low]
    start = len(text) - low
    # Prefer a complete first line without losing the last line of output.
    if start and text[start - 1] != "\n":
        newline = text.find("\n", start, start + low // 2)
        if newline >= 0:
            start = newline + 1
    return text[start:]


def _halve_head(stream: _StreamText) -> None:
    """Split in two a stream whose whole output stayed inside its head.

    Nothing was skipped and there is no tail, so shrinking could only cut
    the end of the output - the part a longer output keeps. Moving the
    second half into the tail first lets the end survive the clipping.
    """
    if stream.skipped == 0 and not stream.tail and stream.head:
        half = len(stream.head) // 2
        stream.head, stream.tail = stream.head[:half], stream.head[half:]


def _fit_envelope(
    data: dict[str, Any], out: _StreamText, err: _StreamText, *, note: str = ""
) -> bool:
    """Shrink the head/tail segments until the envelope fits the budget.

    The budget applies to the serialized envelope, which is also how every
    size limit counts a result. Protect a stream within half the usable
    budget. If both exceed that share, shrink both proportionally.
    ``True`` means something was cut.
    """
    envelope = {"ok": True, "data": data}
    if note:
        envelope["note"] = note
    data["stdout"], data["stderr"] = out.text(), err.text()
    size = serialized_bytes(envelope)
    if size <= MAX_BASH_ENVELOPE_BYTES:
        return False
    limit = MAX_BASH_ENVELOPE_BYTES - _ENVELOPE_MARGIN
    streams = [stream for stream in (out, err) if serialized_bytes(stream.text()) > limit // 2]
    if not streams:  # Metadata alone exceeded the reserved margin.
        streams = [out, err]

    # Account for metadata, protected output and markers before sharing the
    # remaining bytes. A character can cost different amounts at either end.
    costs = []
    for stream in streams:
        if not stream.skipped and not stream.clipped:
            size += _text_cost(_BUDGET_MARK)
            # A short spill past the head buffer can split the final line.
            if len(stream.tail) < len(stream.head):
                stream.head, stream.tail = stream.text(), ""
            _halve_head(stream)
        costs.append((_text_cost(stream.head), _text_cost(stream.tail)))
    total = sum(head + tail for head, tail in costs)
    if not total:
        return False
    available = max(0, total - (size - limit))
    for stream, (head, tail) in zip(streams, costs, strict=True):
        stream.head = _fit_segment(stream.head, available * head // total, tail=False)
        stream.tail = _fit_segment(stream.tail, available * tail // total, tail=True)
        stream.clipped = True
    data["stdout"], data["stderr"] = out.text(), err.text()
    return True


def _finish_output(
    data: dict[str, Any], out: _StreamText, err: _StreamText, *, note: str = ""
) -> None:
    if _fit_envelope(data, out, err, note=note):
        data["truncated"] = True
        message = (
            f"Output exceeded the {MAX_BASH_ENVELOPE_BYTES}-byte result-envelope budget"
            " and was clipped."
        )
        data["note"] = " ".join(filter(None, (data.get("note"), message)))


def fit_bash_notes(result: dict[str, Any]) -> None:
    """Include parameter corrections and optional TaskStop guidance in the budget."""
    excess = serialized_bytes(result) - MAX_BASH_ENVELOPE_BYTES
    if excess <= 0 or not result["ok"]:
        return
    data, note = result["data"], result["note"]
    # Unknown parameter names can be arbitrarily long. Keep both the initial
    # correction and the final handoff hint, leaving room for the clipping notice.
    cost = _text_cost(note)
    room = max(_ENVELOPE_MARGIN - 128, cost - excess)
    if cost > room:
        marker = " ... "
        tail_room = room * 2 // 3
        prefix = _fit_segment(note, room - tail_room - len(marker), tail=False)
        suffix = _fit_segment(note, tail_room, tail=True)
        result["note"] = note = prefix + marker + suffix
        if serialized_bytes(result) <= MAX_BASH_ENVELOPE_BYTES:
            return
    # Previously clipped streams already reserved the margin for these
    # notes. Only intact streams can need their first cut here.
    out = _StreamText(data["stdout"], "", 0)
    err = _StreamText(data["stderr"], "", 0)
    _finish_output(data, out, err, note=note)


def _format_hard_cap(seconds: int) -> str:
    if seconds % 3600 == 0 and seconds >= 3600:
        return f"{seconds // 3600}h"
    return f"{seconds}s"


@dataclass(eq=False)
class _ActiveBash:
    """Per-call foreground process state so multiple Bash calls can run concurrently."""

    proc: subprocess.Popen[bytes] | None = None
    interrupted: bool = False


class BashTool:
    """The Bash tool for one workspace root; safely interruptible at any time.

    When constructed with a :class:`BackgroundCommandManager`, ``timeout`` acts
    as the foreground wait window and commands still running past it hand off
    to the background manager for enforcement of their deadline. Without a
    background manager (e.g. deterministic Goal ``--check`` commands),
    ``timeout`` stays a hard termination limit.
    """

    def __init__(
        self,
        root: Path,
        *,
        background: BackgroundCommandManager | None = None,
        hard_timeout: int | None = None,
    ) -> None:
        self._root = root
        self._background = background
        self._hard_timeout = hard_timeout
        self.run_limits: RunBashLimits | None = None
        self._turn_token: object | None = None
        self._env: dict[str, str | None] | None = None
        self._lock = threading.Lock()
        self._active: set[_ActiveBash] = set()

    def set_env(self, env: dict[str, str | None] | None) -> None:
        """Set environment overrides (``None`` values unset inherited keys)."""
        with self._lock:
            self._env = dict(env) if env else None

    def _subprocess_env(self) -> dict[str, str] | None:
        with self._lock:
            overrides = self._env
        if not overrides:
            return None
        if all(value is None and key not in os.environ for key, value in overrides.items()):
            return None
        env = os.environ.copy()
        for key, value in overrides.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
        return env

    def set_turn_token(self, token: object | None) -> None:
        """Bind the active agent turn token so backgrounded commands track ownership."""
        with self._lock:
            self._turn_token = token

    # ---- interruption -----------------------------------------------------------

    def interrupt(self) -> None:
        """Terminate all running foreground commands and their process groups; idle is a no-op.

        Safe to call from the event-loop thread while ``execute`` runs on
        worker threads. If a command is still starting (entered ``execute`` but
        not yet registered its process), the interrupt is remembered on its
        active entry and applied the moment it spawns, so no command escapes.
        """
        with self._lock:
            procs: list[subprocess.Popen[bytes]] = []
            for active in self._active:
                active.interrupted = True
                if active.proc is not None:
                    procs.append(active.proc)
        for proc in procs:
            self._kill_group(proc)

    def _kill_group(self, proc: subprocess.Popen[bytes]) -> None:
        """SIGTERM the group now and arm a watchdog that escalates to SIGKILL."""
        self._terminate_group(proc)
        threading.Thread(target=self._escalate, args=(proc,), daemon=True).start()

    def _terminate_group(self, proc: subprocess.Popen[bytes]) -> None:
        """SIGTERM the whole process group (the command and its children)."""
        with contextlib.suppress(OSError):
            pp.signal_group(proc, pp.STOP_TERM)

    def _escalate(self, proc: subprocess.Popen[bytes]) -> None:
        """SIGKILL the group after the short grace; reap the direct child."""
        try:
            proc.wait(timeout=_INTERRUPT_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                pp.signal_group(proc, pp.STOP_KILL)
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            proc.wait(timeout=_TERM_GRACE_SECONDS)

    def _terminate_survivors(self, proc: subprocess.Popen[bytes]) -> str | None:
        """Report only signals actually sent and distinguish unconfirmed cleanup."""
        try:
            pp.signal_group(proc, 0)
        except OSError:
            return None
        sent: list[str] = []
        for sig in (pp.STOP_TERM, pp.STOP_KILL):
            with contextlib.suppress(OSError):
                pp.signal_group(proc, sig)
                sent.append("TerminateJobObject" if pp.WINDOWS else sig.name)
            signals = f" ({', then '.join(sent)})" if sent else ""
            unconfirmed = (
                "Snow could not confirm termination of the shell's remaining"
                f" child processes{signals}."
            )
            for remaining in reversed(range(20)):
                try:
                    pp.signal_group(proc, 0)
                except ProcessLookupError:
                    if not sent:  # The group disappeared before we could signal it.
                        return None
                    return (
                        "Snow terminated remaining child processes in the shell's"
                        f" process group on exit{signals}."
                    )
                except PermissionError:
                    # macOS can return EPERM while the signalled group is exiting.
                    # Retry the probe within the existing grace period.
                    if not sent or not remaining:
                        return unconfirmed
                except OSError:
                    return unconfirmed
                time.sleep(_POLL_SECONDS)
        return unconfirmed

    def _reap_child(self, proc: subprocess.Popen[bytes]) -> None:
        """Boundedly reap the direct child so ``exit_code`` is always set."""
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            proc.wait(timeout=_TERM_GRACE_SECONDS)

    # ---- execution ----------------------------------------------------------------

    def execute(self, params: dict) -> dict[str, Any]:
        """Run one validated Bash call; returns the result envelope.

        Parameter validation already happened in the caller. The envelope is
        ``ok`` unless starting the process itself failed with an OS error.
        """
        command = params["command"]
        timeout = params.get("timeout", DEFAULT_BASH_TIMEOUT_SECONDS)
        if params.get("background"):
            timeout = min(timeout, BACKGROUND_HANDOFF_SECONDS)
        active = _ActiveBash()
        with self._lock:
            if tool_cancelled():
                return {"ok": False, "error": {"code": "cancelled", "message": "Command stopped."}}
            self._active.add(active)
        try:
            cwd = self._working_directory(params.get("workdir"))
            limit = None
            if self.run_limits is not None:
                limit = params.get("background_timeout", self.run_limits.default)
            return {
                "ok": True,
                "data": self._run(
                    command, timeout, cwd, background_timeout=limit, active=active
                ),
            }
        except _ShellFailure as failure:
            return {
                "ok": False,
                "error": {"code": failure.code, "message": failure.message},
            }
        finally:
            with self._lock:
                self._active.discard(active)

    def _working_directory(self, workdir: str | None) -> Path:
        """The directory a command runs in.

        ``workdir`` is an ordinary path argument (workspace-relative or
        absolute); ``None`` keeps the workspace root. A working directory
        that is missing or not a directory fails the call before anything
        starts, so a command never runs somewhere it was not meant to.
        """
        if workdir is None:
            return self._root
        if "\x00" in workdir:
            raise _ShellFailure("invalid_params", "workdir must not contain null bytes.")
        given = Path(workdir)
        target = given if given.is_absolute() else self._root / given
        target = target.resolve()
        try:
            display = target.relative_to(self._root).as_posix()
        except ValueError:
            display = target.as_posix()
        try:
            st = os.stat(target)
        except FileNotFoundError as err:
            raise _ShellFailure(
                "not_found", f"Working directory does not exist: {display!r}."
            ) from err
        except NotADirectoryError as err:
            raise _ShellFailure(
                "not_a_directory",
                f"A parent component of {display!r} is not a directory.",
            ) from err
        except OSError as err:
            raise _ShellFailure("io_error", f"Cannot inspect {display!r}.") from err
        if not stat.S_ISDIR(st.st_mode):
            raise _ShellFailure(
                "not_a_directory", f"Working directory is not a directory: {display!r}."
            )
        return target

    def _shell_argv(self, command: str) -> list[str]:
        """Select PowerShell on Windows and Bash or sh on POSIX."""
        if pp.WINDOWS:
            return pp.powershell_argv(command)
        shell = "/bin/bash"
        if not (os.path.isfile(shell) and os.access(shell, os.X_OK)):
            shell = shutil.which("sh") or "/bin/sh"
        argv = [shell, "-c", command]
        if sys.platform != "linux" or not os.access("/proc/self/oom_score_adj", os.W_OK):
            return argv
        # Set the maximum OOM preference before any tool can fork. A parent-side
        # write races fast commands and preexec_fn is unsafe in a threaded agent.
        # exec keeps the managed PID and passes the command unchanged, even if
        # procfs rejects the write.
        setup = 'printf 1000 2>/dev/null >/proc/self/oom_score_adj || :; exec "$@"'
        launcher = "/bin/sh" if os.access("/bin/sh", os.X_OK) else shell
        return [launcher, "-c", setup, "sh", *argv]

    def _effective_hard_timeout(self) -> int:
        if self._hard_timeout is not None:
            return self._hard_timeout
        return MAX_BASH_HARD_TIMEOUT_SECONDS

    def _run(
        self, command: str, timeout: int, cwd: Path | None = None, *,
        background_timeout: int | None = None,
        active: _ActiveBash,
    ) -> dict[str, Any]:
        started_at = time.monotonic()
        try:
            script, env = trace_writes(
                command, self._subprocess_env(), root=self._root,
                bash=not pp.WINDOWS and os.access("/bin/bash", os.X_OK),
            )
            argv = self._shell_argv(script)
            proc = pp.spawn_managed(
                argv,
                cwd=str(self._root if cwd is None else cwd),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except OSError as err:
            raise _ShellFailure("io_error", "Cannot start the command process.") from err
        out_buffer = _StreamBuffer(MAX_BASH_HEAD_BYTES, MAX_BASH_TAIL_BYTES)
        err_buffer = _StreamBuffer(MAX_BASH_HEAD_BYTES, MAX_BASH_TAIL_BYTES)
        stop = threading.Event()
        # Each reader gets its own dup of the raw fd: it reads and closes the
        # copy, while the original stays owned by the Popen io wrapper and is
        # closed exactly once below - the same fd number can then never be
        # closed twice if a reader outlives the call.
        readers: list[threading.Thread] = []
        dup_fds: list[int] = []
        for stream, buffer in ((proc.stdout, out_buffer), (proc.stderr, err_buffer)):
            try:
                dup_fd = os.dup(stream.fileno())
            except OSError:
                for leftover in dup_fds:
                    with contextlib.suppress(OSError):
                        os.close(leftover)
                self._kill_group(proc)
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    proc.wait(timeout=_TERM_GRACE_SECONDS)
                for wrapper in (proc.stdout, proc.stderr):
                    with contextlib.suppress(OSError):
                        wrapper.close()
                raise _ShellFailure(
                    "io_error", "Cannot read the command output streams."
                ) from None
            dup_fds.append(dup_fd)
            readers.append(
                threading.Thread(target=_drain, args=(dup_fd, buffer, stop), daemon=True)
            )
        for reader in readers:
            reader.start()
        with self._lock:
            active.proc = proc
            interrupted_at_start = active.interrupted
        if interrupted_at_start:
            # interrupt() raced with the startup; apply it now.
            self._kill_group(proc)
            timed_out = False
            hard_limit = False
            effective_timeout = timeout
        elif self._background is None:
            timed_out = not self._wait_or_timeout(proc, timeout)
            hard_limit = False
            effective_timeout = timeout
        else:
            hard_cap = background_timeout or self._effective_hard_timeout()
            handoff = background_timeout is not None or hard_cap > timeout
            fg_wait = timeout if handoff else hard_cap
            exited = self._wait_foreground(proc, fg_wait)
            if exited:
                timed_out = False
                hard_limit = False
                effective_timeout = timeout
            else:
                with self._lock:
                    was_interrupted = active.interrupted
                    turn_token = self._turn_token
                    if not was_interrupted and handoff:
                        # Hand off ownership atomically before releasing the lock
                        # so a racing interrupt() won't kill an adopted process.
                        active.proc = None
                        self._active.discard(active)
                if was_interrupted:
                    self._kill_group(proc)
                    timed_out = False
                    hard_limit = False
                    effective_timeout = timeout
                elif not handoff:
                    self._kill_and_wait_hard(proc)
                    timed_out = True
                    hard_limit = True
                    effective_timeout = hard_cap
                else:
                    return self._handoff_to_background(
                        command=command,
                        proc=proc,
                        out_buffer=out_buffer,
                        err_buffer=err_buffer,
                        readers=readers,
                        stop=stop,
                        started_at=started_at,
                        timeout=timeout,
                        hard_cap=hard_cap,
                        from_handoff=background_timeout is not None,
                        turn_token=turn_token,
                    )
        cleanup_note = self._terminate_survivors(proc)
        self._reap_child(proc)
        for reader in readers:
            reader.join(timeout=_READER_JOIN_SECONDS)
        if any(reader.is_alive() for reader in readers):
            # Only a setsid-escaped process can still hold a pipe; stop the
            # drains so the call returns bounded (that process cannot be
            # killed via the process group).
            stop.set()
            for reader in readers:
                reader.join(timeout=_READER_JOIN_SECONDS)
        # Release the io wrappers unconditionally and exactly once: any
        # still-alive drain only holds its dup, never the original fd.
        for stream in (proc.stdout, proc.stderr):
            with contextlib.suppress(OSError):
                stream.close()
        with self._lock:
            interrupted = active.interrupted
        return self._envelope(
            proc,
            out_buffer,
            err_buffer,
            timed_out,
            effective_timeout,
            hard_limit=hard_limit,
            cleanup_note=None if interrupted else cleanup_note,
        )

    def _handoff_to_background(
        self,
        *,
        command: str,
        proc: subprocess.Popen[bytes],
        out_buffer: _StreamBuffer,
        err_buffer: _StreamBuffer,
        readers: list[threading.Thread],
        stop: threading.Event,
        started_at: float,
        timeout: int,
        hard_cap: int,
        from_handoff: bool,
        turn_token: object | None,
    ) -> dict[str, Any]:
        """Register the still-running process in the background manager and return."""
        assert self._background is not None
        info = self._background.register(
            command=command,
            proc=proc,
            out_buffer=out_buffer,
            err_buffer=err_buffer,
            readers=readers,
            stop_readers=stop,
            started_at=started_at,
            foreground_wait_seconds=timeout,
            hard_timeout_seconds=hard_cap,
            from_handoff=from_handoff,
            owner_turn_token=turn_token,
            build_envelope=self._envelope,
            terminate_survivors=self._terminate_survivors,
            reap_child=self._reap_child,
        )
        out_head, out_tail, out_skipped = out_buffer.snapshot()
        err_head, err_tail, err_skipped = err_buffer.snapshot()
        out = _StreamText(out_head, out_tail, skipped=out_skipped)
        err = _StreamText(err_head, err_tail, skipped=err_skipped)
        notes = [
            f"Command {info.command_id} exceeded the {timeout}s foreground wait"
            " and is continuing in the background"
            f" ({_format_hard_cap(hard_cap)} hard limit). Output above is what"
            " was captured so far; there is no final exit_code yet. You will"
            " be notified automatically with the final result when it finishes."
        ]
        if out.skipped:
            notes.append(
                f"stdout exceeded the {MAX_BASH_STREAM_BYTES}-byte stream"
                f" buffer; {out.skipped} middle bytes were skipped."
            )
        if err.skipped:
            notes.append(
                f"stderr exceeded the {MAX_BASH_STREAM_BYTES}-byte stream"
                f" buffer; {err.skipped} middle bytes were skipped."
            )
        data: dict[str, Any] = {
            "backgrounded": True,
            "command_id": info.command_id,
            "pid": proc.pid,
            "status": "running",
            "foreground_wait_seconds": timeout,
            "hard_timeout_seconds": hard_cap,
            "stdout": out.text(),
            "stderr": err.text(),
            "truncated": bool(out.skipped or err.skipped),
            "note": " ".join(notes),
        }
        _finish_output(data, out, err)
        return data

    def _wait_foreground(self, proc: subprocess.Popen[bytes], wait_seconds: float) -> bool:
        """Wait for the child up to ``wait_seconds`` without killing it on expiry."""
        deadline = time.monotonic() + wait_seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return proc.poll() is not None
            try:
                proc.wait(timeout=remaining)
                return True
            except subprocess.TimeoutExpired:
                continue

    def _kill_and_wait_hard(self, proc: subprocess.Popen[bytes]) -> None:
        self._terminate_group(proc)
        try:
            proc.wait(timeout=_TERM_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                pp.signal_group(proc, pp.STOP_KILL)
        proc.wait()

    def _wait_or_timeout(self, proc: subprocess.Popen[bytes], timeout: int) -> bool:
        """Wait for the child up to ``timeout``; kill the group past it.

        Returns ``True`` when the child exited by itself. On the deadline the
        group gets SIGTERM, a short grace, then SIGKILL for hold-outs.
        """
        if self._wait_foreground(proc, timeout):
            return True
        self._kill_and_wait_hard(proc)
        return False

    def _envelope(
        self,
        proc: subprocess.Popen[bytes],
        out_buffer: _StreamBuffer,
        err_buffer: _StreamBuffer,
        timed_out: bool,
        timeout: int,
        *,
        hard_limit: bool = False,
        include_exit: bool = True,
        cleanup_note: str | None = None,
    ) -> dict[str, Any]:
        """Build the bounded result ``data`` for a finished (or live) command."""
        out_head, out_tail, out_skipped = out_buffer.snapshot()
        err_head, err_tail, err_skipped = err_buffer.snapshot()
        out = _StreamText(out_head, out_tail, skipped=out_skipped)
        err = _StreamText(err_head, err_tail, skipped=err_skipped)
        data: dict[str, Any] = {
            "stdout": out.text(),
            "stderr": err.text(),
            "truncated": bool(out.skipped or err.skipped),
        }
        if include_exit:
            data["exit_code"] = proc.returncode
            data["timed_out"] = timed_out
        notes: list[str] = []
        if out.skipped:
            notes.append(
                f"stdout exceeded the {MAX_BASH_STREAM_BYTES}-byte stream"
                f" buffer; {out.skipped} middle bytes were skipped and are"
                " marked in the text."
            )
        if err.skipped:
            notes.append(
                f"stderr exceeded the {MAX_BASH_STREAM_BYTES}-byte stream"
                f" buffer; {err.skipped} middle bytes were skipped and are"
                " marked in the text."
            )
        if include_exit and timed_out:
            if pp.WINDOWS:
                limit = (
                    f"{_format_hard_cap(timeout)} hard runtime limit" if hard_limit
                    else f"{timeout}s timeout"
                )
                notes.append(f"The command exceeded the {limit}. Snow terminated its Windows job.")
            elif hard_limit:
                notes.append(
                    f"The command exceeded the {_format_hard_cap(timeout)} hard"
                    " runtime limit and the process group was terminated"
                    " (SIGTERM, then SIGKILL for survivors)."
                )
            else:
                notes.append(
                    f"The command exceeded the {timeout}s timeout and the"
                    " process group was terminated (SIGTERM, then SIGKILL for"
                    " survivors)."
                )
        elif cleanup_note:
            notes.append(cleanup_note)
        exit_code = proc.returncode
        if include_exit and isinstance(exit_code, int) and exit_code < 0:
            notes.append(
                "A negative exit_code -N means the command was killed by"
                f" signal N (here {-exit_code})."
            )
        if notes:
            data["note"] = " ".join(notes)
        _finish_output(data, out, err)
        return data
