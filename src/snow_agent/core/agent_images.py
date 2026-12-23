"""Image attachments in user input, before and after conversion to neutral parts."""

from __future__ import annotations

import base64
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

MAX_IMAGE_BYTES = 5 * 1024 * 1024
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG_IHDR_PREFIX = PNG_SIGNATURE + b"\0\0\0\rIHDR"


def is_png_bytes(data: bytes) -> bool:
    """Whether ``data`` begins with the 8-byte PNG file signature."""
    return data.startswith(PNG_SIGNATURE)


def validate_png_bytes(raw: bytes) -> tuple[int, int]:
    """Validate PNG bytes against the image attachment rules; return ``(width, height)``."""
    if len(raw) > MAX_IMAGE_BYTES:
        raise ValueError("Expected a PNG up to 5 MiB.")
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
    media_type: str = field(default="image/png", init=False)
    width: int = field(init=False, compare=False)
    height: int = field(init=False, compare=False)
    size_bytes: int = field(init=False, compare=False)
    estimated_tokens: int = field(init=False, compare=False)

    def __post_init__(self) -> None:
        if type(self.number) is not int or self.number < 1:
            raise ValueError("Invalid image number.")
        if not isinstance(self.data, str) or len(self.data) > 4 * ((MAX_IMAGE_BYTES + 2) // 3):
            raise ValueError("Expected a PNG up to 5 MiB.")
        raw = base64.b64decode(self.data, validate=True)
        width, height = validate_png_bytes(raw)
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


def read_png_bytes(target: Path, rel: str, st_size: int) -> bytes:
    """Read and validate one local PNG file within ``MAX_IMAGE_BYTES``."""
    if st_size > MAX_IMAGE_BYTES:
        raise PngReadError(
            "image_too_large",
            f"Image {rel!r} is {st_size} bytes, exceeding the"
            f" {MAX_IMAGE_BYTES}-byte (5 MiB) limit.",
        )
    try:
        with open(target, "rb") as handle:
            raw = handle.read(MAX_IMAGE_BYTES + 1)
    except OSError as err:
        raise PngReadError("io_error", f"Cannot open {rel!r} for reading.") from err
    if len(raw) > MAX_IMAGE_BYTES:
        raise PngReadError(
            "image_too_large",
            f"Image {rel!r} exceeds the {MAX_IMAGE_BYTES}-byte (5 MiB) limit.",
        )
    try:
        validate_png_bytes(raw)
    except ValueError as err:
        raise PngReadError(
            "invalid_image",
            f"File {rel!r} is not a valid PNG image: {err}",
        ) from err
    return raw


def png_image_part(number: int, raw: bytes) -> ImagePart:
    """Validate raw PNG bytes and wrap them as an :class:`ImagePart`."""
    validate_png_bytes(raw)
    return ImagePart(number, base64.b64encode(raw).decode("ascii"))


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
