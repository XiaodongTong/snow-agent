"""Kernel-owned exclusive locks. Keep the holder record readable on Windows."""

from __future__ import annotations

import os

from .platform_fs import open_regular

if os.name == "nt":
    import ctypes as ct
    import msvcrt
    from ctypes import wintypes as wt

    class _Overlapped(ct.Structure):
        _fields_ = [
            ("Internal", ct.c_size_t),
            ("InternalHigh", ct.c_size_t),
            ("Offset", wt.DWORD),
            ("OffsetHigh", wt.DWORD),
            ("hEvent", wt.HANDLE),
        ]

    _kernel = ct.WinDLL("kernel32", use_last_error=True)
    _kernel.LockFileEx.argtypes = [wt.HANDLE, *([wt.DWORD] * 4), ct.POINTER(_Overlapped)]
    _kernel.UnlockFileEx.argtypes = [wt.HANDLE, *([wt.DWORD] * 3), ct.POINTER(_Overlapped)]
    _OFFSET = 0x7FFF_FFFE
else:
    import fcntl


def open_lock(path: os.PathLike, flags: int = os.O_CREAT | os.O_RDWR) -> int:
    return open_regular(path, flags)


def lock_fd(fd: int, *, blocking: bool = True) -> bool:
    if os.name == "nt":
        region = _Overlapped(Offset=_OFFSET)
        flags = 2 if blocking else 3  # EXCLUSIVE_LOCK | FAIL_IMMEDIATELY
        if not _kernel.LockFileEx(msvcrt.get_osfhandle(fd), flags, 0, 1, 0, ct.byref(region)):
            if not blocking and ct.get_last_error() == 33:
                return False
            raise ct.WinError(ct.get_last_error())
    else:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            if blocking:
                raise
            return False
    return True


def unlock_fd(fd: int) -> None:
    if os.name == "nt":
        region = _Overlapped(Offset=_OFFSET)
        if not _kernel.UnlockFileEx(msvcrt.get_osfhandle(fd), 0, 1, 0, ct.byref(region)):
            raise ct.WinError(ct.get_last_error())
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)


def clear_locked_payload(fd: int) -> None:
    os.ftruncate(fd, 0)
    os.lseek(fd, 0, os.SEEK_SET)


def write_locked_payload(fd: int, data: bytes) -> None:
    clear_locked_payload(fd)
    while data:
        count = os.write(fd, data)
        if not count:
            raise OSError("Short lock record write")
        data = data[count:]
