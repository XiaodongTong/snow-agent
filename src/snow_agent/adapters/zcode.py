"""ZCode Desktop bundled CLI (``zcode.cjs``) adapter for delegated execution.

Launch contract (research-verified on 0.17.1,
docs/agent-delegation-research/zcode-cli.md):
``node <zcode.cjs> --cwd <project> --mode yolo --json [--attach <plan>] --prompt
<instruction>`` with the prompt as an argv value; ``--mode yolo`` is passed
explicitly (the CLI default today) so a future default drift cannot silently
change permission behaviour, and the plan snapshot rides as ``--attach`` on
fresh rounds (resume rounds keep the plan in session context). stdout is one
JSON envelope (sessionId/response/usage/projection) printed at turn end —
there is no per-event stream, so the session id is only known once the round
ends and a cancelled round never announces one. The envelope and exit 0 never
prove business success — decided by the workflow core. The CLI has no
``--model`` flag: the model follows the account default. Cancellation is
SIGTERM then SIGKILL on the process group (SIGTERM exits cleanly within
seconds). There is no timeout flag; the worker enforces deadlines at the
process layer. Bundle discovery covers the macOS install paths today; other
platforms point ``SNOW_ZCODE_CJS_PATH`` at their zcode.cjs explicitly.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from ..core.agent_adapters import (
    AgentStartSpec,
    ProbeResult,
    probe_binary,
    run_probe,
)
from ..core.errors import SnowError
from ._process import JsonlProcess, spawn_jsonl_agent

AGENT_NAME = "zcode"
ACCEPTED_VERSIONS = (("0", "17"),)
STOP_SEQUENCE = ((signal.SIGTERM, 10.0), (signal.SIGKILL, 5.0))
# Deployment parameter for non-bundle installs (and tests): an explicit
# override wins even when it points at a missing file, so a wrong value fails
# loudly instead of silently falling back to a different CLI.
CJS_OVERRIDE_ENV = "SNOW_ZCODE_CJS_PATH"
BUNDLE_CANDIDATES = (
    "/Applications/ZCode.app/Contents/Resources/glm/zcode.cjs",
    "~/Applications/ZCode.app/Contents/Resources/glm/zcode.cjs",
)
STATE_DIR_RELATIVE = "~/.zcode/v2"
PING_PROMPT = "只回复一个词：ping。不要做任何其他事。"
NOTE = (
    "zcode headless via bundled CLI; model fixed to account default;"
    " path drifts with app updates"
)
_PING_TIMEOUT_S = 60.0
_STDERR_TAIL = 400


def discover_cjs() -> tuple[str | None, str | None]:
    """Locate the bundled ``zcode.cjs``; returns ``(path, unavailable_reason)``."""
    override = os.environ.get(CJS_OVERRIDE_ENV, "").strip()
    if override:
        if Path(override).is_file():
            return override, None
        return None, f"{CJS_OVERRIDE_ENV} points to a missing file: {override}"
    for candidate in BUNDLE_CANDIDATES:
        path = Path(candidate).expanduser()
        if path.is_file():
            return str(path), None
    return None, (
        "the ZCode Desktop bundle CLI (zcode.cjs) was not found at"
        f" {', '.join(BUNDLE_CANDIDATES)}; install ZCode Desktop or set"
        f" {CJS_OVERRIDE_ENV} to its zcode.cjs path"
    )


def _version_supported(version: str) -> tuple[bool, str]:
    match = re.match(r"^(\d+)\.(\d+)\.\d+$", version.strip())
    if not match:
        return False, f"unrecognized version output: {version.strip()!r}"
    pair = (match.group(1), match.group(2))
    if pair in ACCEPTED_VERSIONS:
        return True, ""
    return (
        False,
        f"version {pair[0]}.{pair[1]}.x is outside the verified baseline"
        " (0.17.1); upgrade acceptance has not been run for it",
    )


def _state_dir() -> Path:
    """The per-user zcode state directory (lazy: tests redirect HOME)."""
    return Path(STATE_DIR_RELATIVE).expanduser()


def _plan_entitlement() -> tuple[bool, str]:
    """Static read of the cached coding-plan entitlements (read-only)."""
    cache = _state_dir() / "coding-plan-cache.json"
    if not cache.is_file():
        return True, "plan cache not written yet; entitlement unknown"
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
        items = data["entryStatus"]["items"]
        statuses = [entry.get("status") for entry in items.values() if isinstance(entry, dict)]
    except (OSError, json.JSONDecodeError, KeyError, TypeError, AttributeError):
        return True, "plan cache unreadable; entitlement unknown"
    available = sum(1 for status in statuses if status == "available")
    if available:
        return True, f"{available} plan entr(ies) available"
    reasons = sorted(
        {
            entry.get("reason", "unavailable")
            for entry in items.values()
            if isinstance(entry, dict)
        }
    )
    return False, "no plan entitlement available: " + ", ".join(reasons)


def _stop_round_group(proc: subprocess.Popen) -> None:
    """Stop one probe round's process group like the worker does.

    A headless round spawns tool subprocesses in its group; SIGKILL on the
    direct child alone would leave them running, so the ladder is
    SIGTERM (clean exit per E5) then SIGKILL.
    """
    for sig, wait_s in ((signal.SIGTERM, 10.0), (signal.SIGKILL, 5.0)):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        try:
            proc.wait(timeout=wait_s)
            return
        except subprocess.TimeoutExpired:
            continue


def _probe_ping(node: str, cjs: str) -> tuple[bool, str]:
    """One minimal headless round: proves the credentials actually work.

    The round runs as its own process group inside a scratch cwd (never the
    caller's working directory) and is stopped through the SIGTERM→SIGKILL
    ladder when it outlives the probe timeout.
    """
    scratch = tempfile.mkdtemp(prefix="zcode-probe-ping-")
    argv = [
        node,
        cjs,
        "--cwd",
        scratch,
        "--mode",
        "yolo",
        "--json",
        "--prompt",
        PING_PROMPT,
    ]
    try:
        proc = subprocess.Popen(
            argv,
            cwd=scratch,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            env={**os.environ, "LC_ALL": "C"},
        )
    except OSError as err:
        shutil.rmtree(scratch, ignore_errors=True)
        return False, f"zcode ping probe failed to start: {err}"
    try:
        stdout, stderr = proc.communicate(timeout=_PING_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        _stop_round_group(proc)
        try:
            proc.communicate(timeout=10.0)
        except subprocess.TimeoutExpired:
            pass
        return False, f"ping probe timed out after {_PING_TIMEOUT_S}s and was stopped"
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    try:
        envelope = json.loads(stdout.strip())
        session_id = envelope.get("sessionId")
    except json.JSONDecodeError:
        session_id = None
    if proc.returncode == 0 and isinstance(session_id, str) and session_id:
        return True, f"ping round completed (session {session_id})"
    detail = (stderr or stdout).decode("utf-8", errors="replace").strip()[-_STDERR_TAIL:]
    return False, detail or f"ping probe exited {proc.returncode} without a session"


def probe() -> ProbeResult:
    """Check bundle CLI, node runtime, version baseline, login and entitlement."""
    result = ProbeResult(agent=AGENT_NAME, available=True, note=NOTE)
    cjs, reason = discover_cjs()
    if cjs is None:
        result.available = False
        result.unavailable_reason = reason
        result.checks.append({"name": "binary", "result": "fail", "detail": reason})
        return result
    result.checks.append({"name": "binary", "result": "pass", "detail": cjs})
    node, reason = probe_binary("node")
    if node is None:
        result.available = False
        result.unavailable_reason = reason
        result.checks.append({"name": "runtime", "result": "fail", "detail": reason})
        return result
    result.checks.append({"name": "runtime", "result": "pass", "detail": node})
    try:
        doctor = run_probe([node, cjs, "doctor"], timeout_s=60.0)
        match = re.search(r"^version:\s*(\d+\.\d+\.\d+)\s*$", doctor.stdout, re.MULTILINE)
        version = match.group(1) if match else ""
        detail = version or (doctor.stderr or doctor.stdout).strip()[-_STDERR_TAIL:]
    except Exception as err:  # noqa: BLE001 - probe reports, never raises
        version = ""
        detail = f"zcode doctor failed: {err}"
    ok, gate = _version_supported(version) if version else (False, detail)
    result.checks.append(
        {"name": "version", "result": "pass" if ok else "fail", "detail": gate or version}
    )
    if not ok:
        result.available = False
        result.unavailable_reason = gate
        return result
    credentials = _state_dir() / "credentials.json"
    logged_in = credentials.is_file()
    result.checks.append(
        {
            "name": "login",
            "result": "pass" if logged_in else "fail",
            "detail": "credentials file present" if logged_in else "credentials file missing",
        }
    )
    if not logged_in:
        result.available = False
        result.unavailable_reason = (
            "zcode is not logged in on this device; run 'zcode login' interactively"
            " or 'zcode login --no-browser' once"
        )
        return result
    entitled, plan_detail = _plan_entitlement()
    result.checks.append(
        {"name": "plan", "result": "pass" if entitled else "fail", "detail": plan_detail}
    )
    if not entitled:
        result.available = False
        result.unavailable_reason = f"zcode plan entitlement unavailable: {plan_detail}"
        return result
    ping_ok, ping_detail = _probe_ping(node, cjs)
    result.checks.append(
        {"name": "ping", "result": "pass" if ping_ok else "fail", "detail": ping_detail}
    )
    if not ping_ok:
        result.available = False
        result.unavailable_reason = f"zcode ping probe failed: {ping_detail}"
    return result


class ZCodeProcess(JsonlProcess):
    """One ``zcode --prompt`` round: stdout is a single envelope at turn end."""

    def _read_stdout(self) -> None:
        assert self._proc.stdout is not None
        chunks: list[str] = []
        for line in self._proc.stdout:
            text = line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            chunks.append(text)
            self._absorb(self._parse_json(text))
        if chunks:
            # The envelope may be pretty-printed over several lines; the whole
            # stdout is one JSON object once the round ends (contract E2: no
            # other stdout content is expected alongside it).
            self._absorb(self._parse_json("\n".join(chunks)))

    @staticmethod
    def _parse_json(text: str) -> dict[str, Any] | None:
        try:
            event = json.loads(text)
        except json.JSONDecodeError:
            return None
        return event if isinstance(event, dict) else None

    def _absorb(self, envelope: dict[str, Any] | None) -> None:
        if envelope is None:
            return
        session_id = envelope.get("sessionId")
        if isinstance(session_id, str) and session_id:
            self.session_id = session_id


class ZCodeAdapter:
    """Launch and resume ZCode CLI rounds with the verified argument set."""

    def __init__(self, node: str | None = None, cjs_path: str | None = None) -> None:
        self._node = node
        self._cjs_path = cjs_path

    def _resolve(self) -> tuple[str, str]:
        node = self._node
        if node is None:
            node, reason = probe_binary("node")
            if node is None:
                raise SnowError(
                    "agent_binary_missing",
                    f"Cannot start zcode: {reason}.",
                    next_steps=(
                        "Install Node.js (the zcode CLI runs as a Node bundle) or"
                        " add it to PATH on this device.",
                    ),
                )
        cjs = self._cjs_path
        if cjs is None:
            cjs, reason = discover_cjs()
            if cjs is None:
                raise SnowError(
                    "agent_binary_missing",
                    f"Cannot start zcode: {reason}.",
                    next_steps=(
                        "Install ZCode Desktop on this device or point"
                        f" {CJS_OVERRIDE_ENV} at its zcode.cjs path.",
                    ),
                )
        return node, cjs

    def _argv(self, spec: AgentStartSpec, *, session_id: str | None = None) -> list[str]:
        node, cjs = self._resolve()
        argv = [node, cjs, "--cwd", str(spec.cwd), "--mode", "yolo", "--json"]
        if session_id is None and spec.attach is not None:
            # a missing plan snapshot would burn a whole model round before the
            # agent reports the unreadable path; fail the start instead
            if not spec.attach.is_file():
                raise SnowError(
                    "agent_start_failed",
                    f"Cannot start zcode: the plan snapshot {spec.attach} is missing.",
                    next_steps=("Resubmit the task so Snow recreates the plan snapshot.",),
                )
            argv += ["--attach", str(spec.attach)]
        if session_id is not None:
            argv += ["--resume", session_id]
        argv += ["--prompt", spec.prompt]
        return argv

    def _spawn(self, argv: list[str], spec: AgentStartSpec) -> ZCodeProcess:
        return spawn_jsonl_agent(
            argv,
            spec,
            product="zcode",
            stop_sequence=STOP_SEQUENCE,
            prompt_stdin=False,
            process_cls=ZCodeProcess,
        )

    def start(self, spec: AgentStartSpec) -> ZCodeProcess:
        """Fresh session: plan snapshot rides as ``--attach``."""
        return self._spawn(self._argv(spec), spec)

    def resume(self, session_id: str, spec: AgentStartSpec) -> ZCodeProcess:
        """Continue the session; ``--resume`` needs the full session id."""
        if not session_id:
            raise SnowError(
                "agent_session_missing",
                "Cannot resume without a native session id.",
                next_steps=("Let Snow start a fresh implement round instead.",),
            )
        return self._spawn(self._argv(spec, session_id=session_id), spec)


Adapter = ZCodeAdapter
