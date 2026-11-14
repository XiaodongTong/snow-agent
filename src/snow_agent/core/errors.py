"""Structured error object shared across the core and surfaced to callers."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class SnowError(Exception):
    """An error with a machine-readable code, a non-sensitive message and next steps."""

    code: str
    message: str
    next_steps: tuple[str, ...] = ()
    details: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"

    def to_dict(self) -> dict[str, Any]:
        obj: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "next_steps": list(self.next_steps),
        }
        if self.details:
            obj["details"] = self.details
        return obj
