"""Local execution: start argv directly, no local shell involved."""

from __future__ import annotations

import os
import subprocess
import time

from . import logutil, util
from . import platform_proc as pp
from .errors import SnowError
from .models import (
    CapturedStream,
    ExecutionRequest,
    ExecutionResult,
    decode_stream,
    interrupted_result,
    result_from_error,
    timeout_result,
    validate_target_argv,
)

# Bounded drain after a kill: the direct child is dead, but a grandchild may
# inherit the pipes and keep them open forever. The deadline keeps the
# caller's total timeout a hard bound (total wait <= timeout + deadline).
_DRAIN_DEADLINE_S = 1.0


class LocalExecutor:
    """Runs an :class:`ExecutionRequest` on the local machine without a shell.

    Local runs always capture; text-mode frontends write ``stdout_raw``/
    ``stderr_raw`` back out after completion.
    """

    def execute(self, request: ExecutionRequest, *, capture: bool = True) -> ExecutionResult:
        stopwatch = util.Stopwatch()
        logutil.log_event("exec_start", host=request.host, transport="local")
        try:
            validate_target_argv(request.argv)
            if request.cwd is not None and not os.path.isdir(request.cwd):
                raise SnowError(
                    "cwd_not_found",
                    f"The working directory {request.cwd!r} does not exist on the local machine.",
                    next_steps=(
                        "Create the directory or pass a --cwd that exists on the execution host.",
                    ),
                )
            stdin = request.stdin if request.stdin is not None else b""
            spawn = pp.spawn_managed if pp.WINDOWS else subprocess.Popen
            proc = spawn(
                list(request.argv),
                cwd=request.cwd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except SnowError as err:
            return self._done(
                request,
                result_from_error(request.host, err, duration_ms=stopwatch.elapsed_ms()),
            )
        except FileNotFoundError:
            return self._done(
                request,
                result_from_error(
                    request.host,
                    SnowError(
                        "executable_not_found",
                        "The program could not be started; it was not found on PATH.",
                        next_steps=("Check the program name, or install it on the local machine.",),
                    ),
                    duration_ms=stopwatch.elapsed_ms(),
                ),
            )
        except PermissionError:
            return self._done(
                request,
                result_from_error(
                    request.host,
                    SnowError(
                        "executable_not_permitted",
                        "The program could not be started; permission was denied.",
                        next_steps=(
                            "Check the execute permission of the program on the local machine."
                        ),
                    ),
                    duration_ms=stopwatch.elapsed_ms(),
                ),
            )
        except OSError:
            return self._done(
                request,
                result_from_error(
                    request.host,
                    SnowError(
                        "process_start_failed",
                        "The program could not be started.",
                        next_steps=("Check the local runtime environment.",),
                    ),
                    duration_ms=stopwatch.elapsed_ms(),
                ),
            )

        stop_reason: str | None = None
        out = err = b""
        try:
            if pp.WINDOWS:
                out, err = self._communicate_windows(proc, stdin, request.timeout)
            else:
                out, err = proc.communicate(input=stdin, timeout=request.timeout)
        except subprocess.TimeoutExpired:
            stop_reason = "timeout"
        except KeyboardInterrupt:
            stop_reason = "interrupted"

        duration = stopwatch.elapsed_ms()

        if stop_reason is not None:
            # The target never confirmed an exit, so the outcome is unknown.
            # Keep whatever output was already captured and drain under a
            # deadline; killed writers mean completeness cannot be claimed
            # unless the drain reaches a clean EOF within the bound.
            if pp.WINDOWS:
                proc.snow_group.kill()
            else:
                proc.kill()
            out, err, drained_complete = self._drain_after_kill(proc)
            out_stream = CapturedStream.decoded(out)
            err_stream = CapturedStream.decoded(err)
            build = timeout_result if stop_reason == "timeout" else interrupted_result
            result = build(
                request.host,
                duration,
                output_complete=drained_complete,
                stdout=out_stream,
                stderr=err_stream,
            )
            return self._done(request, result)

        assert proc.returncode is not None
        status = "completed" if proc.returncode == 0 else "failed"
        stdout_text, stdout_enc, stdout_trunc = decode_stream(out or b"")
        stderr_text, stderr_enc, stderr_trunc = decode_stream(err or b"")
        result = ExecutionResult(
            host=request.host,
            status=status,
            execution="finished",
            exit_code=proc.returncode,
            transport_exit_code=None,
            stdout=stdout_text,
            stderr=stderr_text,
            output_complete=True,
            duration_ms=duration,
            stdout_encoding=stdout_enc,
            stderr_encoding=stderr_enc,
            stdout_truncated=stdout_trunc,
            stderr_truncated=stderr_trunc,
            stdout_raw=out or b"",
            stderr_raw=err or b"",
        )
        return self._done(request, result)

    @staticmethod
    def _communicate_windows(proc, stdin, timeout):
        # Keep Windows reader thread joins interruptible, and send stdin once.
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            remaining = 0.1 if deadline is None else deadline - time.monotonic()
            try:
                return proc.communicate(input=stdin, timeout=max(0, min(0.1, remaining)))
            except subprocess.TimeoutExpired:
                if deadline is not None and time.monotonic() >= deadline:
                    raise
                stdin = None

    @staticmethod
    def _drain_after_kill(proc: subprocess.Popen) -> tuple[bytes, bytes, bool]:
        """Drain the killed process's pipes under a hard deadline.

        Retrying communicate preserves whatever the first attempt already
        read (CPython keeps the partial bytes on the Popen object and reports
        them on a second timeout). Returns ``(stdout, stderr, complete)``
        where ``complete`` is True only when a clean EOF arrived within the
        deadline; grandchildren holding the pipes keep it False.
        """
        try:
            out, err = proc.communicate(timeout=_DRAIN_DEADLINE_S)
            return out or b"", err or b"", True
        except subprocess.TimeoutExpired as exc:
            return exc.output or b"", exc.stderr or b"", False
        except KeyboardInterrupt:
            return b"", b"", False

    @staticmethod
    def _done(request: ExecutionRequest, result: ExecutionResult) -> ExecutionResult:
        error_code = (result.error or {}).get("code")
        logutil.log_event(
            "exec_done",
            host=request.host,
            transport="local",
            duration_ms=result.duration_ms,
            error_code=error_code,
        )
        return result
