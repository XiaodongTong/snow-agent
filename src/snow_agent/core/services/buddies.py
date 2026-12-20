"""Buddy management operations shared by CLI and interactive hosts."""

from typing import Any

from ..agent_buddies import manage_buddies


def agent_buddies(action: str, **values: Any) -> dict[str, Any]:
    return manage_buddies(action, **values)
