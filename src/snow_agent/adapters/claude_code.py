"""Claude Code CLI adapter for delegated execution.

Launch contract (research-verified on 2.1.204/2.1.269, re-smoked on 2.1.204):
``claude -p --output-format stream-json --verbose --permission-mode
bypassPermissions`` with the prompt on stdin; resume appends ``--resume
<session-id>`` and reuses the same session id. The first ``system/init``
event carries ``session_id``; the final ``result`` event ends the turn. The
envelope's ``subtype=success``/exit 0 never proves business success, and the
explicit permission mode is required because newer versions default ``-p`` to
manual approval (verified to deny writes deterministically). Authentication
on this device comes from the user's configured ``claude`` login state; the
probe reports whatever ``claude auth status`` says without touching tokens.
"""

from __future__ import annotations

import json
import re
import signal

from ..core.agent_adapters import (
    AgentStartSpec,
    ProbeResult,
    probe_binary,
    run_probe,
)
from ..core.errors import SnowError
from ._process import JsonlProcess, spawn_jsonl_agent

AGENT_NAME = "claude-code"
ACCEPTED_VERSIONS = ((2, 1, 204), (2, 1, 269))
STOP_SEQUENCE = ((signal.SIGTERM, 10.0), (signal.SIGKILL, 5.0))
_BASE_ARGV = (
    "-p",
    "--output-format",
    "stream-json",
    "--verbose",
    "--permission-mode",
    "bypassPermissions",
)


def _version_supported(version: str) -> tuple[bool, str]:
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", version)
    if not match:
        return False, f"unrecognized version output: {version.strip()!r}"
    triple = tuple(int(part) for part in match.groups())
    if triple in ACCEPTED_VERSIONS:
        return True, ""
    dots = ".".join(str(part) for part in triple)
    return (
        False,
        f"version {dots} is outside the verified baseline (2.1.204/2.1.269);"
        " upgrade acceptance has not been run for it",
    )


def probe() -> ProbeResult:
    """Check binary, verified version baseline and the CLI login state."""
    result = ProbeResult(agent=AGENT_NAME, available=True)
    binary, reason = probe_binary("claude")
    if binary is None:
        result.available = False
        result.unavailable_reason = reason
        result.checks.append({"name": "binary", "result": "fail", "detail": reason})
        return result
    result.checks.append({"name": "binary", "result": "pass", "detail": binary})
    try:
        version = run_probe([binary, "--version"]).stdout
    except Exception as err:  # noqa: BLE001 - probe reports, never raises
        result.available = False
        reason = f"claude --version failed: {err}"
        result.unavailable_reason = reason
        result.checks.append({"name": "version", "result": "fail", "detail": reason})
        return result
    ok, detail = _version_supported(version)
    result.checks.append(
        {"name": "version", "result": "pass" if ok else "fail", "detail": detail or version.strip()}
    )
    if not ok:
        result.available = False
        result.unavailable_reason = detail
        return result
    try:
        auth = run_probe([binary, "auth", "status"])
        logged_in = False
        detail = (auth.stdout or auth.stderr).strip()[-400:]
        if auth.returncode == 0:
            try:
                status = json.loads(auth.stdout)
                logged_in = bool(status.get("loggedIn"))
                method = status.get("authMethod")
                detail = f"loggedIn via {method}" if logged_in else "loggedIn is false"
            except json.JSONDecodeError:
                detail = "auth status did not return JSON"
    except Exception as err:  # noqa: BLE001 - probe reports, never raises
        logged_in = False
        detail = f"claude auth status failed: {err}"
    result.checks.append(
        {"name": "login", "result": "pass" if logged_in else "fail", "detail": detail}
    )
    if not logged_in:
        result.available = False
        result.unavailable_reason = (
            "claude is not logged in on this device; run 'claude login' or configure"
            " the account's authentication in ~/.claude/settings.json"
        )
    return result


class ClaudeCodeProcess(JsonlProcess):
    """One ``claude -p`` round: session_id from the init/result events."""

    def _handle_event(self, event: dict) -> None:
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            session_id = event.get("session_id")
            if self.session_id is None and isinstance(session_id, str) and session_id:
                self.session_id = session_id
        elif kind == "result":
            session_id = event.get("session_id")
            if isinstance(session_id, str) and session_id:
                self.session_id = session_id


class ClaudeCodeAdapter:
    """Launch and resume Claude Code CLI rounds with the verified argument set."""

    def __init__(self, binary: str | None = None) -> None:
        self._binary = binary

    def _resolve_binary(self) -> str:
        if self._binary:
            return self._binary
        binary, reason = probe_binary("claude")
        if binary is None:
            raise SnowError(
                "agent_binary_missing",
                f"Cannot start claude: {reason}.",
                next_steps=("Install the Claude Code CLI or add it to PATH on this device.",),
            )
        return binary

    def _spawn(self, argv: list[str], spec: AgentStartSpec) -> ClaudeCodeProcess:
        return spawn_jsonl_agent(
            argv,
            spec,
            product="claude",
            stop_sequence=STOP_SEQUENCE,
            prompt_stdin=True,
            process_cls=ClaudeCodeProcess,
        )

    def start(self, spec: AgentStartSpec) -> ClaudeCodeProcess:
        """Fresh session: ``claude -p --output-format stream-json ...``."""
        binary = self._resolve_binary()
        return self._spawn([binary, *_BASE_ARGV], spec)

    def resume(self, session_id: str, spec: AgentStartSpec) -> ClaudeCodeProcess:
        """Continue the same session; ``--resume`` keeps the session id."""
        if not session_id:
            raise SnowError(
                "agent_session_missing",
                "Cannot resume without a native session id.",
                next_steps=("Let Snow start a fresh implement round instead.",),
            )
        binary = self._resolve_binary()
        return self._spawn([binary, "-p", "--resume", session_id, *_BASE_ARGV], spec)


Adapter = ClaudeCodeAdapter
