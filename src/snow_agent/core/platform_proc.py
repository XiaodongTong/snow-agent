"""Process ownership, console interrupts and shell selection across platforms."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import weakref
from collections.abc import Callable
from pathlib import Path

WINDOWS = os.name == "nt"
STOP_INT = signal.SIGINT
STOP_TERM = signal.SIGTERM
STOP_KILL = getattr(signal, "SIGKILL", 9)
POWERSHELL_HINT = (
    "Windows (PowerShell via pwsh/powershell.exe). Use PowerShell syntax and Windows paths."
)

if WINDOWS:
    import ctypes as ct
    import msvcrt
    from ctypes import wintypes as wt

    _kernel = ct.WinDLL("kernel32", use_last_error=True)

    def _api(name, result, *args):
        fn = getattr(_kernel, name)
        fn.argtypes = args
        fn.restype = result
        return fn

    H, D, P = wt.HANDLE, wt.DWORD, ct.c_void_p
    _close = _api("CloseHandle", wt.BOOL, H)
    _open_process = _api("OpenProcess", H, D, wt.BOOL, D)
    _exit_code = _api("GetExitCodeProcess", wt.BOOL, H, P)
    _times = _api("GetProcessTimes", wt.BOOL, H, P, P, P, P)
    _create = _api("CreateJobObjectW", H, P, wt.LPCWSTR)
    _configure = _api("SetInformationJobObject", wt.BOOL, H, D, P, D)
    _assign = _api("AssignProcessToJobObject", wt.BOOL, H, H)
    _query = _api("QueryInformationJobObject", wt.BOOL, H, D, P, D, P)
    _terminate = _api("TerminateJobObject", wt.BOOL, H, wt.UINT)
    _peek = _api("PeekNamedPipe", wt.BOOL, H, P, D, P, P, P)
    _snapshot = _api("CreateToolhelp32Snapshot", H, D, D)
    _first = _api("Thread32First", wt.BOOL, H, P)
    _next = _api("Thread32Next", wt.BOOL, H, P)
    _open_thread = _api("OpenThread", H, D, wt.BOOL, D)
    _resume = _api("ResumeThread", D, H)

    class _Limits(ct.Structure):
        _fields_ = [
            ("process_time", ct.c_int64),
            ("job_time", ct.c_int64),
            ("flags", D),
            ("min_ws", ct.c_size_t),
            ("max_ws", ct.c_size_t),
            ("processes", D),
            ("affinity", ct.c_size_t),
            ("priority", D),
            ("scheduling", D),
            ("io", ct.c_uint64 * 6),
            ("memory", ct.c_size_t * 4),
        ]


def windows_start_time(pid: int) -> str | None:
    if not 0 < pid <= 0xFFFFFFFF:
        return None
    handle = _open_process(0x1000, False, pid)
    if not handle:
        return None
    try:
        code = D()
        times = [ct.c_uint64() for _ in range(4)]
        if (
            _times(handle, *(ct.byref(t) for t in times))
            and _exit_code(handle, ct.byref(code))
            and code.value == 259
        ):
            return f"win:{times[0].value}"
        return None
    finally:
        _close(handle)


def pipe_available(fd: int) -> int:
    count = D()
    if not _peek(msvcrt.get_osfhandle(fd), None, 0, None, ct.byref(count), None):
        raise ct.WinError(ct.get_last_error())
    return count.value


def _resume_primary(pid: int) -> None:
    # Popen closes the primary thread handle. Reopen it while the new process
    # is still suspended so no descendant can run outside its job.
    snapshot = _snapshot(4, 0)  # TH32CS_SNAPTHREAD
    if snapshot == ct.c_void_p(-1).value:
        raise ct.WinError(ct.get_last_error())
    try:
        entry = (D * 7)()  # THREADENTRY32
        entry[0] = ct.sizeof(entry)
        more = _first(snapshot, entry)
        while more:
            if entry[3] == pid:
                thread = _open_thread(2, False, entry[2])
                if not thread:
                    raise ct.WinError(ct.get_last_error())
                try:
                    if _resume(thread) == 0xFFFFFFFF:
                        raise ct.WinError(ct.get_last_error())
                    return
                finally:
                    _close(thread)
            more = _next(snapshot, entry)
        raise ProcessLookupError(pid)
    finally:
        _close(snapshot)


class ManagedProcessGroup:
    """One job per Popen. Its lifetime follows the process through background handoff."""

    def __init__(self, proc):
        self.handle = _create(None, None)
        if not self.handle:
            raise ct.WinError(ct.get_last_error())
        self.close = weakref.finalize(self, _close, self.handle)
        limits = _Limits(flags=0x2000)  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not _configure(self.handle, 9, ct.byref(limits), ct.sizeof(limits)):
            raise ct.WinError(ct.get_last_error())
        if not _assign(self.handle, int(proc._handle)):
            raise ct.WinError(ct.get_last_error())

    def group_alive(self) -> bool:
        members = (ct.c_uint64 * 3)()
        if not _query(self.handle, 3, members, ct.sizeof(members), None):
            if ct.get_last_error() == 234:  # ERROR_MORE_DATA
                return True
            raise ct.WinError(ct.get_last_error())
        return bool(ct.cast(members, ct.POINTER(D))[0])

    def kill(self) -> None:
        if not _terminate(self.handle, 1):
            raise ct.WinError(ct.get_last_error())


def _env_path(env) -> str | None:
    if not env:
        return None
    if "PATH" in env:
        return env["PATH"]
    if WINDOWS:
        for key, value in env.items():
            if key.upper() == "PATH":
                return value
    return None


def resolve_program(name: str, cwd=None, *, path=None) -> str | None:
    name = os.fspath(name)
    if os.path.dirname(name):
        candidate = Path(cwd or os.curdir, name).absolute()
        if WINDOWS:
            # Python 3.10/3.11 which() ignores PATHEXT for paths with a directory.
            extensions = [
                ext
                for ext in (os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD").split(";")
                if ext.startswith(".")
            ]
            if candidate.suffix and candidate.is_file():
                return str(candidate)
            if not any(name.lower().endswith(ext.lower()) for ext in extensions):
                for ext in extensions:
                    target = Path(str(candidate) + ext)
                    if target.is_file():
                        return str(target)
            return None
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
        return None
    return shutil.which(name, path=path)


def resolve_argv(argv, cwd=None, env=None):
    if not WINDOWS:
        return argv
    program = resolve_program(argv[0], cwd, path=_env_path(env))
    return [program or argv[0], *argv[1:]]


def spawn_managed(argv, **kwargs) -> subprocess.Popen:
    if not WINDOWS:
        return subprocess.Popen(argv, start_new_session=True, **kwargs)
    flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW | 4
    proc = subprocess.Popen(
        resolve_argv(argv, kwargs.get("cwd"), kwargs.get("env")), creationflags=flags, **kwargs
    )
    try:
        proc.snow_group = ManagedProcessGroup(proc)
        _resume_primary(proc.pid)
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    return proc


def signal_group(proc, sig: int) -> None:
    if not WINDOWS:
        os.killpg(proc.pid, sig)
    elif not proc.snow_group.group_alive():
        raise ProcessLookupError(proc.pid)
    elif sig == STOP_INT:
        try:
            proc.send_signal(signal.CTRL_BREAK_EVENT)
        except OSError:  # no shared console
            proc.snow_group.kill()
    elif sig:
        proc.snow_group.kill()


def stop_verified_tree(pid: int, started_at: str | None) -> None:
    if started_at and windows_start_time(pid) == started_at:
        try:
            subprocess.run(
                ["taskkill.exe", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                creationflags=subprocess.CREATE_NO_WINDOW,
                timeout=10,
            )
        except (subprocess.TimeoutExpired, OSError):
            pass


def spawn_detached(argv, **kwargs) -> subprocess.Popen:
    if not WINDOWS:
        return subprocess.Popen(argv, start_new_session=True, **kwargs)
    flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    return subprocess.Popen(resolve_argv(argv), creationflags=flags, close_fds=True, **kwargs)


def install_async_interrupt(loop, callback, sig=signal.SIGINT) -> Callable[[], None]:
    previous = signal.getsignal(sig)
    try:
        loop.add_signal_handler(sig, callback)
    except (RuntimeError, ValueError, NotImplementedError):
        def _dispatch(*_args) -> None:
            try:
                loop.call_soon_threadsafe(callback)
            except RuntimeError:
                pass

        try:
            signal.signal(sig, _dispatch)
        except (RuntimeError, ValueError):
            return lambda: None
        return lambda: signal.signal(sig, previous)
    return lambda: loop.remove_signal_handler(sig)


def powershell() -> str | None:
    return shutil.which("pwsh") or shutil.which("powershell.exe")


def powershell_argv(command: str) -> list[str]:
    program = powershell()
    if not program:
        raise FileNotFoundError("PowerShell is required on Windows")
    wrapped = (
        "$OutputEncoding = [Console]::InputEncoding = [Console]::OutputEncoding = "
        "[System.Text.UTF8Encoding]::new($false)\n"
        "$global:LASTEXITCODE = $null\n"
        "$_snow_err_count = $Error.Count\n"
        + command
        + "\n"
        "if (-not $?) {"
        " if ($LASTEXITCODE -is [int] -and ($Error.Count -eq $_snow_err_count"
        " -or ($Error.Count -gt 0 -and $Error[0].FullyQualifiedErrorId -like 'NativeCommandError*')))"
        " { exit $LASTEXITCODE }; exit 1 }"
    )
    return [
        program,
        "-NoLogo",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        wrapped,
    ]
