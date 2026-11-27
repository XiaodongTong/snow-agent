"""Bash execution tool for the built-in agent loop.

Implements the ``Bash`` workspace tool as one :class:`BashTool` instance
bound to a workspace root. The tool runs one command with the workspace as
cwd in its own process group (``start_new_session=True``), non-interactively
(``stdin`` is DEVNULL) with the inherited environment, via ``/bin/bash -c``
(or ``sh`` from ``PATH`` when bash is missing). stdout and stderr are
drained concurrently by reader threads over ``os.dup`` copies of the raw
fds with ``select`` and a stop flag, so no output volume on either stream
can deadlock the call; each reader owns only its duplicate descriptor, the
original fds stay owned by the ``Popen`` io wrappers and are closed
exactly once by the worker thread when the call ends - even if a reader
thread is still alive, it holds only its copy.

Invariant: nothing started by the call outlives the call. On every exit
mode - normal exit, timeout, interrupt - the whole process group gets
SIGTERM, then SIGKILL after a short grace, and members that survive the
main process (background children left behind by a finished command) are
terminated the same way right after it exits, so ``sleep 300 & echo
started`` returns immediately and leaves no ``sleep`` behind. An
already-empty group returns without any delay. Known limitation: a process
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

Truncation keeps the head and the true tail of each stream (the tail ring
holds 3/4 of the stream buffer) and marks the skipped middle inline;
envelope-budget clipping shrinks both segments proportionally, so failure
summaries at the end of a long output stay visible.

Caps (module constants):

- ``MAX_BASH_COMMAND_CHARS`` characters per command (8192)
- ``MIN_BASH_TIMEOUT_SECONDS`` / ``DEFAULT_BASH_TIMEOUT_SECONDS`` /
  ``MAX_BASH_TIMEOUT_SECONDS`` timeout range (1 / 120 / 600)
- ``MAX_BASH_HEAD_BYTES`` / ``MAX_BASH_TAIL_BYTES`` head and ring-tail
  segments buffered per output stream (64 KiB / 192 KiB); the middle is
  skipped and counted, ``MAX_BASH_STREAM_BYTES`` is their 256 KiB sum
- ``MAX_BASH_ENVELOPE_BYTES`` serialized result-envelope budget (60 KiB,
  below the agent loop's 64 KiB tool-result bound so the loop never
  re-truncates a Bash result)
"""

from __future__ import annotations

import contextlib
import json
import os
import select
import shutil
import signal
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

#: Maximum characters accepted for one command string.
MAX_BASH_COMMAND_CHARS = 8192
#: Wall-clock timeout applied when the model omits ``timeout``.
DEFAULT_BASH_TIMEOUT_SECONDS = 120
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

BASH_SCHEMA: dict[str, Any] = {
    "type": "function",
    "name": "Bash",
    "description": (
        "Run one shell command with the workspace root as the working"
        " directory and get its exit_code, stdout and stderr. Use it to"
        " run tests, builds or linters after editing files, then act on"
        " the result: fix the code and run again until they pass. The"
        " command runs under /bin/bash -c (or sh) non-interactively -"
        " stdin is closed and the environment is inherited, so it cannot"
        " prompt for input; pass non-interactive flags where needed. A"
        " non-zero exit_code is a normal result, not a tool error: read"
        " the output and react. exit_code -N means the command was killed"
        " by signal N. 'timeout' caps wall-clock seconds (default"
        f" {DEFAULT_BASH_TIMEOUT_SECONDS}, range"
        f" {MIN_BASH_TIMEOUT_SECONDS}-{MAX_BASH_TIMEOUT_SECONDS}); on"
        " timeout the whole process group is terminated and 'timed_out'"
        " is true. Background jobs do not outlive the command: when it"
        " ends, times out or is interrupted, every process it started is"
        " terminated - keep long-running tasks in the foreground. Output"
        " past the per-stream and result-envelope caps is truncated with"
        " the head and the end kept and a marker where the middle was"
        " skipped; 'truncated' is true with a 'note'."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "minLength": 1,
                "maxLength": MAX_BASH_COMMAND_CHARS,
                "description": (
                    "The shell command text; runs with the workspace as cwd."
                ),
            },
            "timeout": {
                "type": "integer",
                "minimum": MIN_BASH_TIMEOUT_SECONDS,
                "maximum": MAX_BASH_TIMEOUT_SECONDS,
                "description": (
                    "Wall-clock seconds before the command's process group"
                    f" is terminated (default {DEFAULT_BASH_TIMEOUT_SECONDS})."
                ),
            },
        },
        "required": ["command"],
        "additionalProperties": False,
    },
}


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

    __slots__ = ("_head", "_tail", "_tail_len", "head_cap", "tail_cap", "total")

    def __init__(self, head_cap: int, tail_cap: int) -> None:
        self.head_cap = head_cap
        self.tail_cap = tail_cap
        self._head = bytearray()
        self._tail: deque[bytes] = deque()
        self._tail_len = 0
        self.total = 0

    def append(self, chunk: bytes) -> None:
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
        return max(self.total - len(self._head) - self._tail_len, 0)

    def segments(self) -> tuple[str, str]:
        """Decoded (head, tail) texts.

        With ``dropped == 0`` the head and tail are contiguous, so they are
        decoded as one block and then split on a character boundary at the
        byte junction: a multi-byte character straddling the junction stays
        whole and falls entire into the tail segment instead of decaying
        into two replacement markers. With bytes skipped in between, the
        segments are unrelated and decode separately.
        """
        head_bytes = bytes(self._head)
        tail_bytes = b"".join(self._tail)
        if self.dropped != 0:
            head = head_bytes.decode("utf-8", errors="replace")
            tail = tail_bytes.decode("utf-8", errors="replace")
            return head, tail
        text = (head_bytes + tail_bytes).decode("utf-8", errors="replace")
        used = 0
        for index, char in enumerate(text):
            width = len(char.encode("utf-8"))
            if used + width > len(head_bytes):
                return text[:index], text[index:]
            used += width
        return text, ""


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
            ready, _, _ = select.select([fd], [], [], _POLL_SECONDS)
            if not ready:
                continue
            chunk = os.read(fd, _CHUNK_BYTES)
            if not chunk:
                return
            buffer.append(chunk)
    except OSError:
        return
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def _serialized_size(envelope: dict[str, Any]) -> int:
    """Envelope size in bytes exactly as it will be shipped (``json.dumps``)."""
    return len(json.dumps(envelope).encode("utf-8"))


def _shrink_segments(stream: _StreamText, cut_chars: int) -> None:
    """Cut ``cut_chars`` from the head's end and the tail's start proportionally.

    The head keeps the start of the output and the tail keeps its end; the
    split between the two follows their serialized cost. Only non-empty
    segments shrink, and ``clipped`` is set only when something was cut.
    """
    head_cost = max(len(json.dumps(stream.head)), 1)
    tail_cost = max(len(json.dumps(stream.tail)), 1)
    share = head_cost + tail_cost
    head_cut = cut_chars * head_cost // share + 1
    tail_cut = cut_chars * tail_cost // share + 1
    if stream.head:
        stream.head = stream.head[: max(len(stream.head) - head_cut, 0)]
        stream.clipped = True
    if stream.tail:
        stream.tail = stream.tail[min(tail_cut, len(stream.tail)) :]
        stream.clipped = True


def _fit_envelope(data: dict[str, Any], out: _StreamText, err: _StreamText) -> bool:
    """Shrink the head/tail segments until the envelope fits the budget.

    The budget applies to the serialized envelope because ``json.dumps``
    escapes non-ASCII as ``\\uXXXX`` (six bytes per character), so raw byte
    counts would understate CJK output. Each stream loses a proportional
    share of characters, cut from the head's end and the tail's start so
    the marker line between the segments always survives. Every iteration
    shrinks non-empty segments, so the loop terminates; ``True`` means
    something was cut.
    """
    envelope = {"ok": True, "data": data}
    data["stdout"], data["stderr"] = out.text(), err.text()
    if _serialized_size(envelope) <= MAX_BASH_ENVELOPE_BYTES:
        return False
    limit = MAX_BASH_ENVELOPE_BYTES - _ENVELOPE_MARGIN
    streams = (out, err)
    for _round in range(64):
        size = _serialized_size(envelope)
        if size <= limit:
            break
        excess = size - limit
        texts = [stream.text() for stream in streams]
        costs = [max(len(json.dumps(text)), 1) for text in texts]
        share = costs[0] + costs[1]
        for stream, text in zip(streams, texts, strict=True):
            cut_chars = excess * len(text) // share + 1
            _shrink_segments(stream, cut_chars)
        # Write the shrunk text back so the next size measurement (and the
        # shipped envelope) reflects the cut.
        data["stdout"], data["stderr"] = out.text(), err.text()
    else:  # pragma: no cover - empty streams are far below the budget
        for stream in streams:
            if stream.head or stream.tail:
                stream.head = ""
                stream.tail = ""
                stream.clipped = True
    data["stdout"], data["stderr"] = out.text(), err.text()
    return out.clipped or err.clipped


class BashTool:
    """The Bash tool for one workspace root; safely interruptible at any time."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._starting = False
        self._interrupt_pending = False

    # ---- interruption -----------------------------------------------------------

    def interrupt(self) -> None:
        """Terminate the running command and its process group; idle is a no-op.

        Safe to call from the event-loop thread while ``execute`` runs on a
        worker. If the command is still starting (spawned but not yet
        registered), the kill is remembered and applied the moment it is
        registered, so a just-started command never escapes.
        """
        with self._lock:
            proc = self._proc
            if proc is None:
                if self._starting:
                    self._interrupt_pending = True
                return
        self._kill_group(proc)

    def _kill_group(self, proc: subprocess.Popen[bytes]) -> None:
        """SIGTERM the group now and arm a watchdog that escalates to SIGKILL."""
        self._terminate_group(proc)
        threading.Thread(target=self._escalate, args=(proc,), daemon=True).start()

    def _terminate_group(self, proc: subprocess.Popen[bytes]) -> None:
        """SIGTERM the whole process group (the command and its children)."""
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGTERM)

    def _escalate(self, proc: subprocess.Popen[bytes]) -> None:
        """SIGKILL the group after the short grace; reap the direct child."""
        try:
            proc.wait(timeout=_INTERRUPT_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            proc.wait(timeout=_TERM_GRACE_SECONDS)

    def _terminate_survivors(self, proc: subprocess.Popen[bytes]) -> None:
        """Kill process-group members that survived the finished command.

        Nothing started by a Bash call outlives the call: after the main
        process exited - normally, on timeout or via interrupt - leftover
        group members (background children) get SIGTERM, a short grace,
        then SIGKILL. An already-empty group returns without any delay.
        """
        try:
            os.killpg(proc.pid, 0)
        except OSError:
            return
        self._terminate_group(proc)
        for _attempt in range(20):
            try:
                os.killpg(proc.pid, 0)
            except OSError:
                return
            time.sleep(_POLL_SECONDS)
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        for _attempt in range(20):
            try:
                os.killpg(proc.pid, 0)
            except OSError:
                return
            time.sleep(_POLL_SECONDS)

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
        with self._lock:
            self._starting = True
        try:
            return {"ok": True, "data": self._run(command, timeout)}
        except _ShellFailure as failure:
            return {
                "ok": False,
                "error": {"code": failure.code, "message": failure.message},
            }
        finally:
            with self._lock:
                self._starting = False
                self._proc = None
                self._interrupt_pending = False

    def _shell_argv(self, command: str) -> list[str]:
        """``/bin/bash -c`` when available, else ``sh`` from ``PATH``."""
        bash = "/bin/bash"
        if os.path.isfile(bash) and os.access(bash, os.X_OK):
            return [bash, "-c", command]
        return [shutil.which("sh") or "/bin/sh", "-c", command]

    def _run(self, command: str, timeout: int) -> dict[str, Any]:
        argv = self._shell_argv(command)
        try:
            proc = subprocess.Popen(
                argv,
                cwd=str(self._root),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,  # the command leads its own process group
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
            self._proc = proc
            interrupted_at_start = self._interrupt_pending
            self._interrupt_pending = False
        if interrupted_at_start:
            # interrupt() raced with the startup; apply it now.
            self._kill_group(proc)
            timed_out = False
        else:
            timed_out = not self._wait_or_timeout(proc, timeout)
        # Nothing started by this call outlives it: terminate whatever is
        # still in the group, reap the child, then give the drains a short
        # bounded window to see EOF.
        self._terminate_survivors(proc)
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
        return self._envelope(proc, out_buffer, err_buffer, timed_out, timeout)

    def _wait_or_timeout(self, proc: subprocess.Popen[bytes], timeout: int) -> bool:
        """Wait for the child up to ``timeout``; kill the group past it.

        Returns ``True`` when the child exited by itself. On the deadline the
        group gets SIGTERM, a short grace, then SIGKILL for hold-outs.
        """
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                proc.wait(timeout=remaining)
                return True
            except subprocess.TimeoutExpired:
                continue
        self._terminate_group(proc)
        try:
            proc.wait(timeout=_TERM_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        return False

    def _envelope(
        self,
        proc: subprocess.Popen[bytes],
        out_buffer: _StreamBuffer,
        err_buffer: _StreamBuffer,
        timed_out: bool,
        timeout: int,
    ) -> dict[str, Any]:
        """Build the bounded result ``data`` for a finished command."""
        out = _StreamText(*out_buffer.segments(), skipped=out_buffer.dropped)
        err = _StreamText(*err_buffer.segments(), skipped=err_buffer.dropped)
        data: dict[str, Any] = {
            "exit_code": proc.returncode,
            "stdout": out.text(),
            "stderr": err.text(),
            "timed_out": timed_out,
            "truncated": bool(out.skipped or err.skipped),
        }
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
        clipped = _fit_envelope(data, out, err)
        if clipped:
            data["truncated"] = True
            notes.append(
                "Output exceeded the"
                f" {MAX_BASH_ENVELOPE_BYTES}-byte result-envelope budget and"
                " was clipped."
            )
        if timed_out:
            notes.append(
                f"The command exceeded the {timeout}s timeout and the"
                " process group was terminated (SIGTERM, then SIGKILL for"
                " survivors)."
            )
        exit_code = proc.returncode
        if isinstance(exit_code, int) and exit_code < 0:
            notes.append(
                "A negative exit_code -N means the command was killed by"
                f" signal N (here {-exit_code})."
            )
        if notes:
            data["note"] = " ".join(notes)
        return data
