"""Minimal agent adapter boundary for delegated execution.

Delivered implementations live in :mod:`snow_agent.adapters` (one module per
product). The registry below is deliberately the only place product names
appear; targets that are not delivered and accepted are never registered, so
``delegate targets`` cannot list them.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass, field, replace
from pathlib import Path
from queue import Queue
from typing import Any

from . import platform_proc as pp
from .delegation_targets import GROK_BUILD_NAMES
from .errors import SnowError
from .model_selection import ModelSelection

AdapterEvent = dict[str, Any]


@dataclass
class AgentStartSpec:
    """Everything an adapter needs to launch one agent round.

    ``attach`` is the read-only plan snapshot for this task; adapters that
    take task input as a CLI attachment (zcode ``--attach``) use it, the
    others deliver it through the prompt's absolute path only. ``selection``
    is the optional task-level provider/model/reasoning/fast pin; adapters
    translate it into their native flags and keep the target's own default
    model when it is empty.
    """

    cwd: Path
    task_dir: Path
    prompt: str
    env: dict[str, str]
    attach: Path | None = None
    selection: ModelSelection | None = None
    steer_socket: Path | None = None


@dataclass
class ProbeResult:
    """Availability of one agent product on this device."""

    agent: str
    available: bool
    checks: list[dict[str, Any]] = field(default_factory=list)
    unavailable_reason: str | None = None
    note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "agent": self.agent,
            "available": self.available,
            "checks": self.checks,
        }
        if self.unavailable_reason:
            payload["unavailable_reason"] = self.unavailable_reason
        if self.note:
            payload["note"] = self.note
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
        self.startup_error: SnowError | None = None
        self.credential_expires_at: str | None = None

    def steer(self, text: str) -> bool:
        return False

    def is_credential_expired(self, exit_code: int | None) -> bool:
        """Whether a failed round ended due to an expired gateway credential."""
        _ = exit_code
        return False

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
        pp.resolve_argv(argv),
        capture_output=True,
        text=True, encoding="utf-8", errors="replace",
        timeout=timeout_s,
        env={**os.environ, "LC_ALL": "C"},
    )


def version_check(output: str) -> dict[str, Any]:
    """The ``version`` check of a probe: the installed version, never a gate.

    Availability is left to the checks that exercise the CLI; comparing the
    number against a list of accepted versions would reject every upgrade of
    the target before Snow had a chance to run on it.
    """
    return {
        "name": "version",
        "result": "pass",
        "detail": " ".join(output.split())[:200] or "no version output",
    }


# Delivered adapter modules by agent name (lazy imports keep the module
# importable without every target's adapter on the import path).
_ADAPTER_MODULES = {
    "snow": "snow",
    "codex": "codex",
    "opencode": "opencode",
    "claude-code": "claude_code",
    "antigravity": "antigravity",
    "zcode": "zcode",
    **dict.fromkeys(GROK_BUILD_NAMES, "cursor"),
}


def _adapter_module(agent: str):
    import importlib

    return importlib.import_module(f"snow_agent.adapters.{_ADAPTER_MODULES[agent]}")


def adapter_registry() -> dict[str, str]:
    """Map every accepted target name to its delivered adapter module."""
    return dict(_ADAPTER_MODULES)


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
    return replace(_adapter_module(agent).probe(), agent=agent)


def catalog_for(agent: str) -> dict[str, Any]:
    """The agent's provider/model/reasoning catalog on this device.

    Raises ``unknown_agent`` for undelivered names and an adapter-specific
    ``SnowError`` when the native catalog cannot be read.
    """
    validate_agent_name(agent)
    return {**_adapter_module(agent).catalog(), "agent": agent}


def adapter_for(agent: str):
    """Return the adapter class for a registered agent name."""
    validate_agent_name(agent)
    return _adapter_module(agent).Adapter


def append_mode(agent: str) -> str | None:
    if agent not in _ADAPTER_MODULES:
        return None
    return getattr(_adapter_module(agent), "APPEND_MODE", None)


def running_session(agent: str, pid: int, cwd: Path) -> str | None:
    lookup = getattr(_adapter_module(agent), "running_session", None)
    return lookup(pid, cwd) if lookup else None


def stop_sequence(agent: str) -> tuple[tuple[int, float], ...]:
    """The adapter's cancellation ladder as ``(signal, grace seconds)`` pairs.

    Antigravity needs SIGINT first (its documented interrupt path); the
    others stop on SIGTERM like Codex. Callers that only hold a recorded
    agent pid (adoption after a worker crash) use this to stop the round
    the way its product expects.
    """
    validate_agent_name(agent)

    default = ((pp.STOP_TERM, 10.0), (pp.STOP_KILL, 5.0))
    return getattr(_adapter_module(agent), "STOP_SEQUENCE", default)


def settle_session(agent: str, session_id: str | None) -> None:
    """Stop a native session whose turn may outlive its process group.

    Called once the group is gone. Only a target that executes outside the
    launched process needs this (OpenCode's background service); adapters
    without a ``settle_session`` own the turn in the process group and do
    nothing.
    """
    if not session_id or agent not in adapter_registry():
        return
    getattr(_adapter_module(agent), "settle_session", lambda _session_id: None)(session_id)


def native_viewer(agent: str, session_id: str) -> tuple[str, str]:
    """Per-product (command, hint) for inspecting a native conversation."""
    if agent == "snow":
        return (
            f"snow-agent agent sessions show {session_id}",
            "Inspect the saved conversation on the execution device with"
            " 'snow-agent agent sessions show <session-id>'.",
        )
    if agent == "codex":
        return (
            f"codex resume {session_id}",
            "On the execution device run 'codex resume <session-id>' to inspect the"
            " native conversation; pause/block this task before taking it over.",
        )
    if agent == "opencode":
        return (
            f"opencode session export {session_id}",
            "On the execution device run 'opencode session export <session-id>'"
            " ('opencode export <session-id>' before 2.x) for a read-only dump"
            " of the native conversation; pause/block this task before resuming"
            " it interactively.",
        )
    if agent == "claude-code":
        return (
            f"claude --resume {session_id}",
            "On the execution device run 'claude --resume <session-id>' to inspect"
            " the native conversation; pause/block this task before taking it over.",
        )
    if agent == "antigravity":
        return (
            f"agy --conversation {session_id}",
            "Antigravity conversations are stored under"
            " ~/.gemini/antigravity-cli/conversations/ on the execution device;"
            " continuing with 'agy --conversation <id>' starts a new turn, so"
            " pause/block this task first.",
        )
    if agent == "zcode":
        return (
            f"node <zcode.cjs> --resume {session_id}",
            "The zcode CLI ships inside the ZCode Desktop bundle (macOS:"
            " /Applications/ZCode.app/Contents/Resources/glm/zcode.cjs); continuing"
            " with 'node <zcode.cjs> --resume <id>' starts a new turn on the next"
            " prompt, so pause/block this task first. Session data lives in"
            " ~/.zcode/cli/db/db.sqlite and the ~/.zcode/cli/log/ JSONL files on"
            " the execution device.",
        )
    if agent in GROK_BUILD_NAMES:
        return (
            f"grok --resume {session_id}",
            "On the execution device run 'grok --resume <session-id>' or"
            " 'cursor-agent --resume <session-id>' to inspect the native"
            " conversation; pause/block this task before taking it over.",
        )
    return ("", "No native viewer is known for this agent.")


__all__ = [
    "AdapterEvent",
    "AgentProcess",
    "AgentStartSpec",
    "ProbeResult",
    "adapter_for",
    "adapter_registry",
    "append_mode",
    "running_session",
    "catalog_for",
    "native_viewer",
    "probe_binary",
    "stop_sequence",
    "probe_target",
    "run_probe",
    "settle_session",
    "validate_agent_name",
    "version_check",
]
