"""Shared process plumbing for JSONL-emitting agent CLIs.

The adapters for OpenCode, Claude Code and Antigravity drive plain CLI
processes whose stdout is one JSON object per line; the turn ends when the
process exits (their exit codes and envelopes never prove business success —
that decision stays in the workflow core). ``JsonlProcess`` owns the process
group started with ``start_new_session``, feeds the prompt (stdin or argv per
product contract) and leaves per-product event handling to subclasses.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from threading import Thread
from typing import Any

from ..core import platform_proc as pp
from ..core.agent_adapters import AgentProcess, AgentStartSpec
from ..core.errors import SnowError

_STDERR_TAIL_BYTES = 8192


class JsonlProcess(AgentProcess):
    """One CLI agent round: process group + stdout/stderr reader threads.

    ``stop_sequence`` is the escalation ladder for :meth:`stop` (Antigravity
    needs SIGINT first; the others stop on SIGTERM like Codex).
    """

    def __init__(
        self,
        proc: subprocess.Popen[bytes],
        argv_label: str,
        stop_sequence: tuple[tuple[int, float], ...],
    ) -> None:
        super().__init__()
        self._proc = proc
        self._argv_label = argv_label
        self._stop_sequence = stop_sequence
        self.stderr_tail = ""
        self.exit_code: int | None = None
        self._threads = [
            Thread(target=self._read_stdout, daemon=True),
            Thread(target=self._read_stderr, daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    # ---- per-product event handling ------------------------------------------

    def _handle_event(self, event: dict[str, Any]) -> None:
        """Inspect one parsed stdout line; set ``session_id`` / queue events."""

    # ---- process lifecycle -----------------------------------------------------

    @property
    def pid(self) -> int | None:
        return self._proc.pid

    @property
    def pgid(self) -> int | None:
        return self._proc.pid if self._proc.pid else None

    def _read_stdout(self) -> None:
        assert self._proc.stdout is not None
        for line in self._proc.stdout:
            text = line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                event = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict):
                if event.get("type") == "error" or event.get("event") == "error" or (
                    event.get("type") == "result" and event.get("is_error") is True
                ):
                    self.events.put({"type": "turn.failed"})
                self._handle_event(event)

    def _read_stderr(self) -> None:
        assert self._proc.stderr is not None
        data = self._proc.stderr.read() or b""
        try:
            self.stderr_tail = data[-_STDERR_TAIL_BYTES:].decode("utf-8", errors="replace")
        except Exception:
            self.stderr_tail = ""

    def poll(self) -> int | None:
        return self._proc.poll()

    def wait(self, timeout: float | None = None) -> int | None:
        try:
            self.exit_code = self._proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None
        for thread in self._threads:
            thread.join(timeout=5)
        return self.exit_code

    def group_alive(self) -> bool:
        """True while any member of the agent process group exists."""
        pgid = self.pgid
        if pgid is None:
            return False
        try:
            pp.signal_group(self._proc, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def stop(self, *, grace_s: float = 10.0) -> None:
        """Escalate through ``stop_sequence`` to the group; verify it is gone."""
        pgid = self.pgid
        if pgid is None:
            return
        for sig, wait_s in self._stop_sequence:
            try:
                pp.signal_group(self._proc, sig)
            except (ProcessLookupError, PermissionError):
                break
            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline:
                if self._proc.poll() is not None and not self.group_alive():
                    self.exit_code = self._proc.returncode
                    return
                time.sleep(0.2)
        try:
            self.exit_code = self._proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass

    def join(self, timeout: float = 5.0) -> None:
        for thread in self._threads:
            thread.join(timeout=timeout)


def spawn_jsonl_agent(
    argv: list[str],
    spec: AgentStartSpec,
    *,
    product: str,
    stop_sequence: tuple[tuple[int, float], ...],
    prompt_stdin: bool = True,
    process_cls: type[JsonlProcess] | None = None,
) -> JsonlProcess:
    """Spawn one agent round and return its :class:`JsonlProcess`.

    ``prompt_stdin`` selects the product's prompt channel: OpenCode and
    Claude Code read the prompt from stdin (EOF right after); Antigravity's
    ``--print`` takes the prompt as an argv value and does not read stdin.
    """
    env = {**os.environ, **spec.env}
    stdin_target = subprocess.PIPE if prompt_stdin else subprocess.DEVNULL
    try:
        proc = pp.spawn_managed(
            argv,
            cwd=str(spec.cwd),
            stdin=stdin_target,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
    except OSError as err:
        raise SnowError(
            "agent_start_failed",
            f"Starting {product} failed: {err}",
            next_steps=(f"Check the {product} installation on this device.",),
        ) from err
    if prompt_stdin:
        assert proc.stdin is not None
        try:
            proc.stdin.write(spec.prompt.encode("utf-8"))
            proc.stdin.flush()
        except OSError:
            pass  # agent died immediately; the observer path reports it
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass
    cls = process_cls or JsonlProcess
    return cls(proc, argv_label=argv[0], stop_sequence=stop_sequence)
