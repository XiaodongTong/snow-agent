"""Minimal agent adapter boundary for delegated execution.

The first phase ships exactly one implementation (Codex CLI, see
:mod:`snow_agent.adapters.codex`). The registry below is deliberately the
only place product names appear; targets that are not delivered and accepted
are never registered, so ``delegate targets`` cannot list them.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from queue import Queue
from typing import Any

from .errors import SnowError

AdapterEvent = dict[str, Any]


@dataclass
class AgentStartSpec:
    """Everything an adapter needs to launch one agent round."""

    cwd: Path
    task_dir: Path
    prompt: str
    env: dict[str, str]


@dataclass
class ProbeResult:
    """Availability of one agent product on this device."""

    agent: str
    available: bool
    checks: list[dict[str, Any]] = field(default_factory=list)
    unavailable_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "agent": self.agent,
            "available": self.available,
            "checks": self.checks,
        }
        if self.unavailable_reason:
            payload["unavailable_reason"] = self.unavailable_reason
        return payload


class AgentProcess:
    """One running agent round owned by the worker.

    Subclasses own the real process (and its group); ``events`` receives
    machine-readable turn events, ``session_id`` is set as soon as the native
    session is known.
    """

    def __init__(self) -> None:
        self.events: Queue[AdapterEvent] = Queue()
        self.session_id: str | None = None

    @property
    def pid(self) -> int | None:
        raise NotImplementedError

    @property
    def pgid(self) -> int | None:
        raise NotImplementedError

    def wait(self, timeout: float | None = None) -> int | None:
        """Wait for the direct agent process; returns its exit code."""
        raise NotImplementedError

    def poll(self) -> int | None:
        raise NotImplementedError

    def stop(self, *, grace_s: float = 10.0) -> None:
        """Ask the process group to stop, escalate after the grace period."""
        raise NotImplementedError

    def group_alive(self) -> bool:
        """Whether any process in the agent's group is still running."""
        raise NotImplementedError


def probe_binary(program: str) -> tuple[str | None, str | None]:
    """Resolve a program on PATH; returns ``(path, unavailable_reason)``."""
    found = shutil.which(program)
    if not found:
        return None, f"the '{program}' executable was not found on PATH"
    return found, None


def run_probe(argv: list[str], *, timeout_s: float = 30.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        env={**os.environ, "LC_ALL": "C"},
    )


def adapter_registry() -> dict[str, str]:
    """Delivered and accepted adapter names (first phase: Codex only)."""
    from ..adapters import codex as codex_adapter

    return {"codex": codex_adapter.AGENT_NAME}


def validate_agent_name(agent: str) -> None:
    if agent not in adapter_registry():
        raise SnowError(
            "unknown_agent",
            f"Agent {agent!r} is not an available delegation target.",
            next_steps=(
                "Run 'snow-agent delegate targets' to list available agents on this"
                " device.",
            ),
        )


def probe_target(agent: str) -> ProbeResult:
    """Probe one registered agent product on this device."""
    if agent not in adapter_registry():
        return ProbeResult(
            agent=agent,
            available=False,
            checks=[],
            unavailable_reason=f"no adapter for {agent!r} is delivered in this build",
        )
    from ..adapters import codex as codex_adapter

    if agent == codex_adapter.AGENT_NAME:
        return codex_adapter.probe()
    return ProbeResult(agent=agent, available=False, unavailable_reason="unknown adapter")


def adapter_for(agent: str):
    """Return the adapter class for a registered agent name."""
    validate_agent_name(agent)
    from ..adapters import codex as codex_adapter

    return codex_adapter.CodexAdapter


__all__ = [
    "AdapterEvent",
    "AgentProcess",
    "AgentStartSpec",
    "ProbeResult",
    "adapter_for",
    "adapter_registry",
    "probe_binary",
    "probe_target",
    "run_probe",
    "validate_agent_name",
]
