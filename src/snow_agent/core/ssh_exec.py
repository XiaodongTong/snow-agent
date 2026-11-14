"""SSH transport: drive the local OpenSSH client with an argument array.

The remote side runs one generated ``sh -c`` invocation: a static wrapper
script (see :mod:`snow_agent.core.wrapper`) receives the correlation id,
optional cwd and target argv as positional parameters, so no user input is
concatenated into script text. stderr is filtered through the control-record
parser, and the target exit record — not the ``ssh`` exit status — decides
whether the business command ran.
"""

from __future__ import annotations

import subprocess
import sys
import threading

from . import logutil, util
from .config import HostConfig
from .controlproto import ControlRecord, ControlRecordParser
from .errors import SnowError
from .models import (
    DEFAULT_OUTPUT_LIMIT,
    CapturedStream,
    ExecutionRequest,
    ExecutionResult,
    interrupted_result,
    result_from_error,
    timeout_result,
    validate_target_argv,
)
from .wrapper import build_remote_command

CONNECT_TIMEOUT_S = 10
SERVER_ALIVE_INTERVAL_S = 10
SERVER_ALIVE_COUNT_MAX = 3
_READ_CHUNK = 65536


class SshExecutor:
    """Runs an :class:`ExecutionRequest` on a registered SSH host.

    With ``capture=True`` (JSON mode) output is captured into the result with
    a per-stream limit and truncation markers; with ``capture=False`` (text
    mode) output streams live to the process stdout/stderr and result fields
    stay empty.
    """

    def __init__(self, host: HostConfig, *, output_limit: int = DEFAULT_OUTPUT_LIMIT) -> None:
        self._host = host
        self._output_limit = output_limit

    def execute(self, request: ExecutionRequest, *, capture: bool = True) -> ExecutionResult:
        stopwatch = util.Stopwatch()
        correlation_id = util.new_correlation_id()
        logutil.log_event("exec_start", host=self._host.name, transport="ssh", cid=correlation_id)

        try:
            validate_target_argv(request.argv)
            self._validate_cwd(request.cwd)
            remote_command = build_remote_command(correlation_id, request.cwd, request.argv)
            argv = self._ssh_argv(remote_command)
        except SnowError as err:
            return self._done(
                request,
                result_from_error(request.host, err, duration_ms=stopwatch.elapsed_ms()),
                correlation_id,
            )

        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except FileNotFoundError:
            return self._done(
                request,
                result_from_error(
                    request.host,
                    SnowError(
                        "ssh_client_missing",
                        "The local ssh client could not be started; it was not found on PATH.",
                        next_steps=("Install OpenSSH or make sure 'ssh' is on the local PATH.",),
                    ),
                    duration_ms=stopwatch.elapsed_ms(),
                ),
                correlation_id,
            )
        except OSError:
            return self._done(
                request,
                result_from_error(
                    request.host,
                    SnowError(
                        "process_start_failed",
                        "The local ssh client could not be started.",
                        next_steps=("Check the local runtime environment.",),
                    ),
                    duration_ms=stopwatch.elapsed_ms(),
                ),
                correlation_id,
            )

        parser = ControlRecordParser(correlation_id)
        out_chunks: list[bytes] = []
        err_chunks: list[bytes] = []

        if capture:
            stdout_sink = out_chunks.append
            stderr_sink = err_chunks.append
        else:
            stdout_sink = self._stream_sink(sys.stdout.buffer)
            stderr_sink = self._stream_sink(sys.stderr.buffer)

        def pump(source, sink) -> None:
            while True:
                # read1 returns whatever is available now; a plain read would
                # wait for the full chunk size and defeat live streaming.
                chunk = source.read1(_READ_CHUNK)
                if not chunk:
                    return
                sink(chunk)

        def pump_stderr(source) -> None:
            while True:
                chunk = source.read1(_READ_CHUNK)
                if not chunk:
                    return
                cleaned = parser.feed(chunk)
                if cleaned:
                    stderr_sink(cleaned)

        def feed_stdin(pipe) -> None:
            try:
                if request.stdin:
                    pipe.write(request.stdin)
                    pipe.flush()
            except OSError:
                pass  # transport died early; the outcome path reports it
            finally:
                try:
                    pipe.close()
                except OSError:
                    pass

        threads = [
            threading.Thread(target=pump, args=(proc.stdout, stdout_sink), daemon=True),
            threading.Thread(target=pump_stderr, args=(proc.stderr,), daemon=True),
            threading.Thread(target=feed_stdin, args=(proc.stdin,), daemon=True),
        ]
        for thread in threads:
            thread.start()

        stop_reason: str | None = None
        try:
            proc.wait(timeout=request.timeout)
        except subprocess.TimeoutExpired:
            stop_reason = "timeout"
        except KeyboardInterrupt:
            stop_reason = "interrupted"
        if stop_reason is not None:
            # Kill only the local wait and connection; the remote process tree
            # is not guaranteed to stop in the phase-1 sync entry.
            proc.kill()
            proc.wait()
        for thread in threads:
            thread.join()
        tail = parser.finish()
        if tail:
            stderr_sink(tail)

        result = self._outcome(
            request=request,
            records=parser.records,
            returncode=proc.returncode,
            stopped=stop_reason,
            raw_out=b"".join(out_chunks) if capture else None,
            raw_err=b"".join(err_chunks) if capture else None,
            duration_ms=stopwatch.elapsed_ms(),
        )
        return self._done(request, result, correlation_id)

    # ---- helpers -----------------------------------------------------------

    def _ssh_argv(self, remote_command: str) -> list[str]:
        return [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "ForwardAgent=no",
            "-o",
            "ClearAllForwardings=yes",
            "-T",
            "-o",
            f"ConnectTimeout={CONNECT_TIMEOUT_S}",
            "-o",
            f"ServerAliveInterval={SERVER_ALIVE_INTERVAL_S}",
            "-o",
            f"ServerAliveCountMax={SERVER_ALIVE_COUNT_MAX}",
            "--",
            self._host.ssh_destination,
            remote_command,
        ]

    @staticmethod
    def _validate_cwd(cwd: str | None) -> None:
        if cwd is None:
            return
        if not cwd.startswith("/") or any(ord(ch) < 32 or ord(ch) == 127 for ch in cwd):
            raise SnowError(
                "invalid_cwd",
                "For remote execution --cwd must be an absolute path on the target host.",
                next_steps=("Use an absolute target path such as /Users/example/workspace.",),
            )

    @staticmethod
    def _stream_sink(stream):
        def sink(chunk: bytes) -> None:
            try:
                stream.write(chunk)
                # Under a pipe the stream is block-buffered; without a flush
                # per write the output would only appear at completion.
                stream.flush()
            except (OSError, ValueError):
                pass

        return sink

    def _outcome(
        self,
        *,
        request: ExecutionRequest,
        records: list[ControlRecord],
        returncode: int | None,
        stopped: str | None,
        raw_out: bytes | None,
        raw_err: bytes | None,
        duration_ms: int,
    ) -> ExecutionResult:
        exit_record = next((rec for rec in records if rec.kind == "exit"), None)
        prep_record = next((rec for rec in records if rec.kind == "prep"), None)
        killed = stopped is not None

        out_stream = CapturedStream.decoded(raw_out, self._output_limit)
        err_stream = CapturedStream.decoded(raw_err, self._output_limit)

        transport_exit = None if killed else returncode
        # Claiming output completeness requires a cleanly closed transport:
        # after a local kill, and after ssh's own failure exit (255), the
        # remaining output may never arrive even if an exit record arrived.
        output_complete = (not killed) and returncode != 255

        if exit_record is not None:
            # A valid target exit record wins over the ssh exit status, even 255.
            exit_code = int(exit_record.value)
            return ExecutionResult(
                host=request.host,
                status="completed" if exit_code == 0 else "failed",
                execution="finished",
                exit_code=exit_code,
                transport_exit_code=transport_exit,
                stdout=out_stream.text,
                stderr=err_stream.text,
                output_complete=output_complete,
                duration_ms=duration_ms,
                stdout_encoding=out_stream.encoding,
                stderr_encoding=err_stream.encoding,
                stdout_truncated=out_stream.truncated,
                stderr_truncated=err_stream.truncated,
                stdout_raw=out_stream.raw,
                stderr_raw=err_stream.raw,
            )

        if prep_record is not None:
            # The wrapper confirmed the target never started.
            if prep_record.value == "cwd":
                err = SnowError(
                    "remote_cwd_unavailable",
                    "The target reported that the requested working directory is not available.",
                    next_steps=(
                        "Verify the directory exists on the target host"
                        " and is accessible to the SSH user.",
                        "Run 'snow-agent host test' to inspect the target environment.",
                    ),
                    details={"stage": "cwd"},
                )
            else:
                err = SnowError(
                    "remote_executable_not_found",
                    "The target reported that the requested executable"
                    " could not be found or is not executable.",
                    next_steps=(
                        "Check the program name, or register its absolute path"
                        " with 'snow-agent command add'.",
                        "Run 'snow-agent command check <name>' after adjusting the configuration.",
                    ),
                    details={"stage": "exec"},
                )
            return result_from_error(
                request.host,
                err,
                duration_ms=duration_ms,
                output_complete=output_complete,
                transport_exit_code=transport_exit,
                stdout=out_stream,
                stderr=err_stream,
            )

        # No valid record: the result is unknown, never inferred. Whatever
        # output was captured before the transport ended is kept for the
        # caller, marked incomplete.
        if stopped == "timeout":
            return timeout_result(
                request.host,
                duration_ms,
                output_complete,
                stdout=out_stream,
                stderr=err_stream,
            )
        if stopped == "interrupted":
            return interrupted_result(
                request.host,
                duration_ms,
                output_complete,
                stdout=out_stream,
                stderr=err_stream,
            )
        code = "transport_failed" if returncode == 255 else "execution_unknown"
        err = SnowError(
            code,
            "The SSH session ended without a result record from the target; "
            "whether the command ran is unknown.",
            next_steps=(
                "Run 'snow-agent host test' to check connection"
                " and non-interactive authentication.",
                "Verify network reachability, ssh configuration,"
                " and that the host key is trusted in known_hosts.",
                "Check on the target host whether the command had any effect before repeating it.",
            ),
        )
        return result_from_error(
            request.host,
            err,
            execution="unknown",
            duration_ms=duration_ms,
            output_complete=output_complete,
            transport_exit_code=transport_exit,
            stdout=out_stream,
            stderr=err_stream,
        )

    @staticmethod
    def _done(
        request: ExecutionRequest, result: ExecutionResult, cid: str | None = None
    ) -> ExecutionResult:
        error_code = (result.error or {}).get("code")
        logutil.log_event(
            "exec_done",
            host=request.host,
            transport="ssh",
            cid=cid,
            duration_ms=result.duration_ms,
            error_code=error_code,
        )
        return result
