"""Read a bitmap only on an explicit paste gesture. Never write a temporary file."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import unquote, urlsplit

from ...core import platform_fs as fs
from ...core.agent_image_normalization import MAX_SOURCE_BYTES, ImageTooLarge
from ...core.agent_images import ImagePart, png_image_part

# AppKit also handles screenshots offered only as TIFF. Write binary data
# directly to stdout so neither shell quoting nor text decoding touches it.
_MAC = r"""
ObjC.import('stdlib')
ObjC.import('AppKit')
function run() {
    const board = $.NSPasteboard.generalPasteboard
    let png = board.dataForType($.NSPasteboardTypePNG)
    if (!png.js) {
        const tiff = board.dataForType($.NSPasteboardTypeTIFF)
        if (!tiff.js) return
        const bitmap = $.NSBitmapImageRep.imageRepWithData(tiff)
        png = bitmap.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $({}))
    }
    if (png.length > MAX_BYTES) $.exit(2)
    $.NSFileHandle.fileHandleWithStandardOutput.writeData(png)
}
"""
_WINDOWS = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
$image = [Windows.Forms.Clipboard]::GetImage()
if ($image) {
    $buffer = New-Object IO.MemoryStream
    $image.Save($buffer, [Drawing.Imaging.ImageFormat]::Png)
    if ($buffer.Length -gt MAX_BYTES) { exit 2 }
    $buffer.WriteTo([Console]::OpenStandardOutput())
}
"""


class ClipboardError(Exception):
    """A safe diagnostic for the chat transcript."""


def terminal_image_path(text: str) -> Path | None:
    """Recognize the single temporary PNG that terminals paste on Cmd+V."""
    if len(text) > 4096 or text.casefold().count("pasted-image-") != 1:
        return None
    value = text.strip()
    if any(c in value for c in "\r\n\0"):
        return None
    if value[:1] in ("'", '"') and value.endswith(value[0]):
        value = value[1:-1]
    if value.startswith("file:///"):
        uri = urlsplit(value)
        if uri.query or uri.fragment:
            return None
        value = unquote(uri.path)
        if sys.platform == "win32" and re.match(r"^/[A-Za-z]:/", value):
            value = value[1:]
    elif os.name == "posix":
        value = value.replace(r"\ ", " ")
    path = Path(value)
    if not path.is_absolute() or not re.fullmatch(r"pasted-image-[\w-]+\.png", path.name, re.I):
        return None
    # Only recognize terminal-generated paths. Leave ordinary file references,
    # mixed text and other local paths untouched.
    if ".." in path.parts or any(c in value for c in "\r\n\0"):
        return None
    root = Path(tempfile.gettempdir())
    if path.is_relative_to(root) or path.is_relative_to(root.resolve()):
        return path
    return None


def read_terminal_image(number: int, path: Path) -> ImagePart:
    """Snapshot the bytes now. The terminal can remove its file at any time."""
    try:
        if fs.is_symlink_or_junction(path) or not path.resolve(strict=True).is_relative_to(
            Path(tempfile.gettempdir()).resolve()
        ):
            raise ClipboardError("Cannot attach this temporary image. Try ctrl+v.")
        with os.fdopen(fs.open_regular(path, os.O_RDONLY), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ClipboardError("Expected a regular PNG file. Try ctrl+v.")
            data = stream.read(MAX_SOURCE_BYTES + 1)
    except (OSError, RuntimeError):
        raise ClipboardError("Cannot read the terminal's temporary image. Try ctrl+v.") from None
    return _png(number, data)


def _command() -> list[str]:
    if sys.platform == "darwin":
        return ["/usr/bin/osascript", "-l", "JavaScript", "-e", _MAC]
    if sys.platform == "win32" or os.environ.get("WSL_DISTRO_NAME"):
        shell = shutil.which("powershell.exe") or shutil.which("pwsh") or "powershell.exe"
        return [shell, "-NoProfile", "-NonInteractive", "-STA", "-Command", _WINDOWS]
    if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-paste"):
        return ["wl-paste", "--no-newline", "--type", "image/png"]
    if shutil.which("xclip"):
        return ["xclip", "-selection", "clipboard", "-target", "image/png", "-out"]
    raise ClipboardError("Image paste requires wl-paste (Wayland) or xclip (X11).")


def read_image(number: int) -> ImagePart | None:
    command = _command()
    command[-1] = command[-1].replace("MAX_BYTES", str(MAX_SOURCE_BYTES))
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=4,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise ClipboardError("Could not read the system clipboard.") from None
    if result.returncode == 2:
        raise ClipboardError(f"Clipboard image exceeds {MAX_SOURCE_BYTES // (1024 * 1024)} MiB.")
    if result.returncode and command[0] not in ("wl-paste", "xclip"):
        raise ClipboardError("Could not read the clipboard image.")
    if result.returncode or not result.stdout:
        return None
    return _png(number, result.stdout)


def _png(number: int, data: bytes) -> ImagePart:
    try:
        return png_image_part(number, data)
    except ImageTooLarge as err:
        raise ClipboardError(f"{err} Copy a smaller image.") from None
    except ValueError:
        raise ClipboardError("Invalid clipboard image. Try copying a PNG screenshot.") from None
