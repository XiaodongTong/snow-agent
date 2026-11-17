"""OpenCode CLI adapter for delegated execution.

Launch contract (research-verified on 1.18.x, re-smoked on 1.19.5):
``opencode run --format json --auto`` with the prompt on stdin; resume is
``opencode run -s <session-id> --format json --auto``. ``--auto`` auto-approves
permissions that are not explicitly denied so delegated runs match human
full-access usage (``ask`` rules otherwise auto-reject in headless). Execution
ownership stays in the ``run`` process itself (it embeds the server; there is
no attach client), so cancelling means stopping this process group. The NDJSON
stream carries ``sessionID`` on every line; exit 0 only means the turn ended
and exit 1 with ``Error:`` on stderr marks infrastructure failure — business
success is decided by the workflow core, never here.

No explicit ``-m`` model flag is passed: with credentials present the CLI
selects an authenticated model; the probe rejects the no-credentials state
explicitly because OpenCode would silently fall back to an anonymous free
model.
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

AGENT_NAME = "opencode"
ACCEPTED_VERSIONS = (("1", "18"), ("1", "19"))
STOP_SEQUENCE = ((signal.SIGTERM, 10.0), (signal.SIGKILL, 5.0))
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _version_supported(version: str) -> tuple[bool, str]:
    match = re.match(r"^(\d+)\.(\d+)\.\d+", version.strip())
    if not match:
        return False, f"unrecognized version output: {version.strip()!r}"
    pair = (match.group(1), match.group(2))
    if pair in ACCEPTED_VERSIONS:
        return True, ""
    return (
        False,
        f"version {pair[0]}.{pair[1]}.x is outside the verified baseline"
        " (1.18.x/1.19.x); upgrade acceptance has not been run for it",
    )


def _credentials_count(output: str) -> int:
    match = re.search(r"(\d+) credential", _ANSI_RE.sub("", output))
    return int(match.group(1)) if match else 0


def _permission_summary(config_output: str) -> str:
    """Summarize configured permission rules for probe detail only.

    Availability no longer depends on this: Snow always launches with ``--auto``,
    which auto-approves ``ask`` rules (explicit ``deny`` still applies).
    """
    try:
        config = json.loads(config_output)
    except json.JSONDecodeError:
        return "could not parse 'opencode debug config' output"
    permission = config.get("permission") if isinstance(config, dict) else None
    if permission is None:
        return "no permission configuration found (defaults to ask; --auto covers it)"
    if isinstance(permission, str):
        return f"permission: {permission}; launch uses --auto"
    if isinstance(permission, dict):
        return (
            "permission rules: "
            + json.dumps(permission, ensure_ascii=False)
            + "; launch uses --auto"
        )
    return "unrecognized permission configuration shape; launch uses --auto"


def probe() -> ProbeResult:
    """Check binary, verified version baseline and credentials."""
    result = ProbeResult(agent=AGENT_NAME, available=True)
    binary, reason = probe_binary("opencode")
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
        reason = f"opencode --version failed: {err}"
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
        auth = run_probe([binary, "auth", "list"])
        credentials = _credentials_count(auth.stdout + auth.stderr)
        detail = f"{credentials} stored credential(s)"
    except Exception as err:  # noqa: BLE001 - probe reports, never raises
        credentials = 0
        detail = f"opencode auth list failed: {err}"
    result.checks.append(
        {"name": "credentials", "result": "pass" if credentials else "fail", "detail": detail}
    )
    if not credentials:
        result.available = False
        result.unavailable_reason = (
            "opencode has no stored credentials; without them it silently routes"
            " tasks to an anonymous free model. Run 'opencode login' on this device."
        )
        return result
    try:
        config = run_probe([binary, "debug", "config"])
        permission_detail = _permission_summary(config.stdout)
    except Exception as err:  # noqa: BLE001 - probe reports, never raises
        permission_detail = f"opencode debug config failed: {err}; launch still uses --auto"
    result.checks.append(
        {
            "name": "permission",
            "result": "pass",
            "detail": permission_detail[-400:],
        }
    )
    return result


class OpenCodeProcess(JsonlProcess):
    """One ``opencode run`` round: sessionID rides on every NDJSON line."""

    def _handle_event(self, event: dict) -> None:
        session_id = event.get("sessionID")
        if self.session_id is None and isinstance(session_id, str) and session_id:
            self.session_id = session_id


class OpenCodeAdapter:
    """Launch and resume OpenCode CLI rounds with the verified argument set."""

    def __init__(self, binary: str | None = None) -> None:
        self._binary = binary

    def _resolve_binary(self) -> str:
        if self._binary:
            return self._binary
        binary, reason = probe_binary("opencode")
        if binary is None:
            raise SnowError(
                "agent_binary_missing",
                f"Cannot start opencode: {reason}.",
                next_steps=("Install the OpenCode CLI or add it to PATH on this device.",),
            )
        return binary

    def _spawn(self, argv: list[str], spec: AgentStartSpec) -> OpenCodeProcess:
        return spawn_jsonl_agent(
            argv,
            spec,
            product="opencode",
            stop_sequence=STOP_SEQUENCE,
            prompt_stdin=True,
            process_cls=OpenCodeProcess,
        )

    def start(self, spec: AgentStartSpec) -> OpenCodeProcess:
        """Fresh session with ``--auto`` so ask permissions are auto-approved."""
        binary = self._resolve_binary()
        return self._spawn([binary, "run", "--format", "json", "--auto"], spec)

    def resume(self, session_id: str, spec: AgentStartSpec) -> OpenCodeProcess:
        """Continue the same session with ``-s <session-id>`` and ``--auto``."""
        if not session_id:
            raise SnowError(
                "agent_session_missing",
                "Cannot resume without a native session id.",
                next_steps=("Let Snow start a fresh implement round instead.",),
            )
        binary = self._resolve_binary()
        return self._spawn(
            [binary, "run", "-s", session_id, "--format", "json", "--auto"],
            spec,
        )


Adapter = OpenCodeAdapter
