"""Image attachments in user input, before and after conversion to neutral parts."""

from __future__ import annotations

import base64
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from .agent_image_normalization import (
    MAX_BASE64_BYTES,
    MAX_EDGE,
    MAX_SOURCE_BYTES,
    ImageTooLarge,
    jpeg_dimensions,
    normalize_png,
)

# Stored PNGs from older sessions were limited by decoded byte length.
_LEGACY_PNG_BYTES = 5 * 1024 * 1024
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG_IHDR_PREFIX = PNG_SIGNATURE + b"\0\0\0\rIHDR"


def is_png_bytes(data: bytes) -> bool:
    """Whether ``data`` begins with the 8-byte PNG file signature."""
    return data.startswith(PNG_SIGNATURE)


def validate_png_bytes(raw: bytes) -> tuple[int, int]:
    """Validate PNG bytes against the image attachment rules; return ``(width, height)``."""
    if not raw.startswith(_PNG_IHDR_PREFIX):
        raise ValueError("Invalid PNG.")
    width, height = (int.from_bytes(raw[i : i + 4], "big") for i in (16, 20))
    if not width or not height or b"IEND" not in raw[-12:]:
        raise ValueError("Incomplete PNG.")
    return width, height


@dataclass(frozen=True)
class ImagePart:
    number: int
    data: str = field(repr=False)
    type: str = field(default="image", init=False)
    media_type: str = "image/png"
    width: int = field(init=False, compare=False)
    height: int = field(init=False, compare=False)
    size_bytes: int = field(init=False, compare=False)
    estimated_tokens: int = field(init=False, compare=False)

    def __post_init__(self) -> None:
        if type(self.number) is not int or self.number < 1:
            raise ValueError("Invalid image number.")
        # History and IPC already contain the chosen bytes. Never re-encode them.
        if not isinstance(self.data, str) or len(self.data) > 4 * ((_LEGACY_PNG_BYTES + 2) // 3):
            raise ValueError("Invalid image data.")
        raw = base64.b64decode(self.data, validate=True)
        if self.media_type == "image/png" and len(raw) <= _LEGACY_PNG_BYTES:
            width, height = validate_png_bytes(raw)
        elif self.media_type == "image/jpeg" and len(self.data) <= MAX_BASE64_BYTES:
            width, height = jpeg_dimensions(raw)
            if max(width, height) > MAX_EDGE:
                raise ValueError("Oversized JPEG attachment.")
        else:
            raise ValueError("Invalid image attachment.")
        # A rough patch count for local budgeting. Actual usage comes from the provider.
        patches = ((width + 31) // 32) * ((height + 31) // 32)
        object.__setattr__(self, "width", width)
        object.__setattr__(self, "height", height)
        object.__setattr__(self, "size_bytes", len(raw))
        object.__setattr__(self, "estimated_tokens", min(4096, patches))

    @property
    def label(self) -> str:
        return f"[Image #{self.number}]"

    @property
    def data_url(self) -> str:
        return f"data:{self.media_type};base64,{self.data}"


class PngReadError(ValueError):
    """Structured failure when reading a PNG file from disk."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _check_source_size(size: int) -> None:
    if size > MAX_SOURCE_BYTES:
        raise ImageTooLarge(f"PNG source exceeds {MAX_SOURCE_BYTES // (1024 * 1024)} MiB.")


def png_image_part(number: int | Callable[[], int], raw: bytes) -> ImagePart:
    """Normalize a fresh attachment before allocating its label."""
    _check_source_size(len(raw))
    payload = normalize_png(raw, *validate_png_bytes(raw))
    media_type = "image/png" if is_png_bytes(payload) else "image/jpeg"
    return ImagePart(
        number() if callable(number) else number,
        base64.b64encode(payload).decode("ascii"),
        media_type,
    )


def read_png_image(target: Path, rel: str, st_size: int, number: Callable[[], int]) -> ImagePart:
    """Read a bounded source file and return the exact attachment sent to the model."""
    try:
        _check_source_size(st_size)
        with open(target, "rb") as handle:
            raw = handle.read(MAX_SOURCE_BYTES + 1)
        return png_image_part(number, raw)
    except OSError as err:
        raise PngReadError("io_error", f"Cannot open {rel!r} for reading.") from err
    except ImageTooLarge as err:
        raise PngReadError("image_too_large", f"Image {rel!r}: {err}") from err
    except ValueError as err:
        raise PngReadError("invalid_image", f"File {rel!r} is not a valid PNG image.") from err


def png_read_data(
    rel: str, image: ImagePart, *, offset: int | None = None, limit: int | None = None
) -> dict[str, object]:
    """Structured ``Read`` metadata envelope for one PNG image (no raw base64)."""
    data: dict[str, object] = {
        "path": rel,
        "media_type": image.media_type,
        "width": image.width,
        "height": image.height,
        "bytes": image.size_bytes,
        "image": image.label,
    }
    if offset is not None or limit is not None:
        data["note"] = "Line offset/limit do not apply to PNG images."
    return data


@dataclass(frozen=True)
class ImageSpan:
    start: int
    image: ImagePart

    @property
    def end(self) -> int:
        return self.start + len(self.image.label)

    def shifted(self, delta: int) -> ImageSpan:
        return ImageSpan(self.start + delta, self.image)


class ImagePrompt(str):
    """A display string with explicit attachments for the inbox and draft history.

    Ordinary strings, including typed or pasted copies of a label, never resolve
    to an attachment. Use prompt_slice / join_prompt when composing model input.
    """

    images: tuple[ImageSpan, ...]

    def __new__(cls, text: str, images: tuple[ImageSpan, ...]) -> ImagePrompt:
        obj = super().__new__(cls, text)
        end = 0
        for span in images:
            if span.start < end or not text.startswith(span.image.label, span.start):
                raise ValueError("Invalid image position.")
            end = span.end
        obj.images = images
        return obj

    def __getnewargs__(self) -> tuple[str, tuple[ImageSpan, ...]]:
        return str(self), self.images


def images_of(text: str) -> tuple[ImageSpan, ...]:
    return text.images if isinstance(text, ImagePrompt) else ()


def prompt_slice(text: str, start: int, end: int | None = None) -> str:
    result = text[start:end]
    spans = tuple(
        s.shifted(-start)
        for s in images_of(text)
        if start <= s.start and s.end <= start + len(result)
    )
    return ImagePrompt(result, spans) if spans else result


def prompt_tail(text: str, start: int = 0) -> str:
    """Trim a command prefix and surrounding whitespace, preserving offsets."""
    tail = text[start:]
    return prompt_slice(text, len(text) - len(tail.lstrip()), len(text.rstrip()))


def join_prompt(parts: Sequence[str], separator: str = "") -> str:
    text = separator.join(parts)
    spans = []
    offset = 0
    for part in parts:
        spans.extend(s.shifted(offset) for s in images_of(part))
        offset += len(part) + len(separator)
    return ImagePrompt(text, tuple(spans)) if spans else text
