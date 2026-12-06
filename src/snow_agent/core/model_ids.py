"""Split flat target model ids into base, effort and fast suffixes."""

from __future__ import annotations

import re

#: Reasoning-strength suffixes that targets bake into flat model ids
#: (Antigravity, legacy Cursor). Order matters only for display.
EFFORT_SUFFIXES = ("low", "medium", "high", "xhigh", "max", "ultra", "none")

_SUFFIX_RE = re.compile(
    r"^(?P<base>.+?)(?:-(?P<effort>" + "|".join(EFFORT_SUFFIXES) + r"))?(?P<fast>-fast)?$"
)


def split_flat_model_id(model_id: str) -> tuple[str, str | None, bool]:
    """Decompose a flat id like ``grok-4.7-high-fast`` into base/effort/fast.

    Ambiguous ids keep their full form as ``base`` (the id stays usable
    verbatim); the split is only metadata for the reasoning/fast columns.
    """
    match = _SUFFIX_RE.match(model_id)
    if not match or not match.group("base"):
        return model_id, None, False
    return (
        match.group("base"),
        match.group("effort"),
        bool(match.group("fast")),
    )
