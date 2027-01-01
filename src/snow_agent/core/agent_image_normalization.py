"""Normalize new PNG attachments once, before they enter conversation history."""

from __future__ import annotations

from io import BytesIO
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from PIL import Image

MAX_EDGE = 2000
MAX_BASE64_BYTES = 5 * 1024 * 1024
# Bound local reads independently of the model's encoded payload budget.
MAX_SOURCE_BYTES = 64 * 1024 * 1024
SMALL_PIXELS = 256 * 256
PNG_PASSTHROUGH_BYTES = 384 * 1024
JPEG_QUALITIES = (80, 70, 55, 40)


class ImageTooLarge(ValueError):
    """A source or encoded image exceeded its resource budget."""


def _base64_size(raw: bytes) -> int:
    return (len(raw) + 2) // 3 * 4


def _transparent(image: Image.Image) -> bool:
    # Match OpenCode's sample at the center of each cell, including partial alpha.
    if image.mode != "RGBA":
        return False
    width, height = image.size
    cols, rows = min(64, width), min(64, height)
    pixels = image.load()
    count = 0
    for row in range(rows):
        y = (2 * row + 1) * height // (2 * rows)
        for col in range(cols):
            x = (2 * col + 1) * width // (2 * cols)
            if pixels[x, y][3] < 250:
                count += 1
    return count * 20 > cols * rows


def _encode(image: Image.Image, quality: int | None) -> bytes:
    buffer = BytesIO()
    if quality is None:
        image.save(buffer, "PNG")
    else:
        rgb = image if image.mode == "RGB" else image.convert("RGB")
        rgb.save(buffer, "JPEG", quality=quality)
    return buffer.getvalue()


def _fit(image: Image.Image, transparent: bool) -> bytes:
    from PIL import Image

    scale = min(1, MAX_EDGE / max(image.size))
    width, height = (max(1, int(edge * scale + 0.5)) for edge in image.size)
    while True:
        size = (width, height)
        frame = image if size == image.size else image.resize(size, Image.Resampling.LANCZOS)
        png_first = transparent or width * height <= SMALL_PIXELS
        qualities = (None, *JPEG_QUALITIES) if png_first else (*JPEG_QUALITIES, None)
        for quality in qualities:
            candidate = _encode(frame, quality)
            if _base64_size(candidate) <= MAX_BASE64_BYTES:
                return candidate
        if size == (1, 1):
            raise ImageTooLarge("Cannot fit image within the Base64 limit.")
        width, height = max(1, width * 3 // 4), max(1, height * 3 // 4)


def normalize_png(raw: bytes, width: int, height: int) -> bytes:
    from PIL import Image

    if Image.MAX_IMAGE_PIXELS and width * height > Image.MAX_IMAGE_PIXELS:
        raise ImageTooLarge("PNG exceeds the decoder pixel limit.")
    encoded = _base64_size(raw)
    fits = max(width, height) <= MAX_EDGE and encoded <= MAX_BASE64_BYTES
    try:
        with Image.open(BytesIO(raw), formats=("PNG",)) as source:
            source.load()
            if fits and (encoded <= PNG_PASSTHROUGH_BYTES or width * height <= SMALL_PIXELS):
                return raw
            # Expand palette and color-key transparency before sampling or resizing.
            image = source
            if source.mode not in ("RGB", "RGBA") or "transparency" in source.info:
                image = source.convert("RGBA")
            transparent = _transparent(image)
            if fits:
                if transparent:
                    return raw
                jpeg = _encode(image, JPEG_QUALITIES[0])
                return jpeg if _base64_size(jpeg) < encoded else raw
            return _fit(image, transparent)
    except (OSError, SyntaxError, OverflowError, Image.DecompressionBombError) as err:
        raise ValueError("Invalid PNG image.") from err


def jpeg_dimensions(raw: bytes) -> tuple[int, int]:
    """Read the header of a stored JPEG without transcoding its pixels."""
    from PIL import Image

    if not raw.endswith(b"\xff\xd9"):
        raise ValueError("Incomplete JPEG.")
    try:
        with Image.open(BytesIO(raw), formats=("JPEG",)) as image:
            return image.size
    except (OSError, SyntaxError, OverflowError, Image.DecompressionBombError) as err:
        raise ValueError("Invalid JPEG image.") from err
