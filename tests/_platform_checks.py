"""Kernel-dependent assertions used by the same behavioral tests."""

import os
import sys
from pathlib import Path

from snow_agent.core.platform_fs import is_symlink_or_junction
from snow_agent.core.util import process_alive


def assert_private(path, mode):
    path = Path(path)
    if os.name == "nt":
        assert not is_symlink_or_junction(path)
        assert path.is_dir() if mode == 0o700 else path.is_file()
        assert os.access(path, os.R_OK | os.W_OK)
    else:
        assert path.stat().st_mode & 0o777 == mode


def probe_pid(pid):
    if os.name == "nt":
        if not process_alive(pid):
            raise ProcessLookupError(pid)
    else:
        os.kill(pid, 0)


def windows_launcher(source: str) -> bytes:
    """Build a console-script launcher for a Python test double, preserving argv."""
    import io
    from zipfile import ZipFile

    stream = io.BytesIO()
    with ZipFile(stream, "w") as package:
        package.writestr("__main__.py", source)
    try:
        from pip._vendor.distlib.scripts import ScriptMaker
    except ImportError:
        import ensurepip
        import platform
        import struct

        wheel = next((Path(ensurepip.__file__).parent / "_bundled").glob("pip-*.whl"))
        machine = "-arm" if platform.machine().lower() == "arm64" else ""
        bits = struct.calcsize("P") * 8
        with ZipFile(wheel) as pip:
            launcher = pip.read(f"pip/_vendor/distlib/t{bits}{machine}.exe")
    else:
        launcher = ScriptMaker(None, None)._get_launcher("t")
    return launcher + f'#!"{sys.executable}"\n'.encode() + stream.getvalue()


def shell_command(posix: str, powershell: str) -> str:
    return powershell if os.name == "nt" else posix


def powershell_child(child_file, parent_file=None):
    parent = f"Set-Content -Encoding ascii {parent_file} $PID; " if parent_file else ""
    return (
        parent
        + "$p = Start-Process -NoNewWindow -PassThru -FilePath '"
        + sys.executable.replace("'", "''")
        + "' -ArgumentList '-c \"import time;time.sleep(30)\"'; "
        + f"Set-Content -Encoding ascii {child_file} $p.Id; "
    )
