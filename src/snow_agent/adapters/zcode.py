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
prove business success — decided by the workflow core. A private account
configuration pins Start Plan or the connected Coding Plan per task. Cancellation is
SIGTERM then SIGKILL on the process group (SIGTERM exits cleanly within
seconds). There is no timeout flag; the worker enforces deadlines at the
process layer. Bundle discovery covers the macOS install paths today; other
platforms point ``SNOW_ZCODE_CJS_PATH`` at their zcode.cjs explicitly.
The bundled provider source is discovered next to the CLI or under Desktop
Resources/config and supplied consistently to probes, starts and resumes.
"""

from __future__ import annotations

import json
import os
import plistlib
import re
import shutil
import signal
import subprocess
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any

from ..core.agent_adapters import (
    AgentStartSpec,
    ProbeResult,
    probe_binary,
    run_probe,
)
from ..core.errors import SnowError
from ..core.model_catalog import zcode_catalog
from ._process import JsonlProcess, spawn_jsonl_agent

AGENT_NAME = "zcode"
ACCEPTED_VERSIONS = (("0", "17"),)
STOP_SEQUENCE = ((signal.SIGTERM, 10.0), (signal.SIGKILL, 5.0))
# Deployment parameter for non-bundle installs (and tests): an explicit
# override wins even when it points at a missing file, so a wrong value fails
# loudly instead of silently falling back to a different CLI.
CJS_OVERRIDE_ENV = "SNOW_ZCODE_CJS_PATH"
BUILTIN_PROVIDER_ENV = "ZCODE_BUILTIN_PROVIDER_CONFIG_FILE"
BUNDLE_CANDIDATES = (
    "/Applications/ZCode.app/Contents/Resources/glm/zcode.cjs",
    "~/Applications/ZCode.app/Contents/Resources/glm/zcode.cjs",
)
STATE_DIR_RELATIVE = "~/.zcode/v2"
PING_PROMPT = "只回复一个词：ping。不要做任何其他事。"
NOTE = "zcode headless; Start Plan preferred, then connected Coding Plan; no personal fallback"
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


def _provider_env(cjs: str, env: dict[str, str] | None = None) -> dict[str, str]:
    """Supply the installed provider bundle without changing account/model selection.

    The 0.17.1 node bundle searches a source-tree relative path that misses
    Desktop's Resources/config directory. Pass the bundled source only: the
    CLI still manages its active provider cache and personal configuration.
    Explicit caller/worker environment values take precedence.
    """
    overrides = dict(env or {})
    if overrides.get(BUILTIN_PROVIDER_ENV, os.environ.get(BUILTIN_PROVIDER_ENV, "")).strip():
        return overrides
    root = Path(cjs).expanduser().resolve().parent
    for candidate in (
        root / "provider" / "zcode-builtin.json",
        root.parent / "config" / "provider" / "zcode-builtin.json",
    ):
        if candidate.is_file():
            overrides[BUILTIN_PROVIDER_ENV] = str(candidate)
            break
    return overrides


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


def _prepare_model(cjs: str, task_dir: Path) -> dict[str, Any]:
    resources = Path(cjs).resolve().parent.parent
    desktop = resources.parent / "MacOS" / "ZCode"
    if not desktop.is_file():
        raise SnowError(
            "agent_account_unavailable", "ZCode Desktop account runtime was not found.",
            next_steps=("Install ZCode Desktop with its account runtime on this device.",),
        )
    helper = Path(__file__).with_name("zcode_runtime.mjs")
    task_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    # A prior worker may have been killed before it removed its private account file.
    for stale in task_dir.glob("zcode-runtime-*"):
        if stale.is_dir() and not stale.is_symlink():
            shutil.rmtree(stale)
    try:
        with (resources.parent / "Info.plist").open("rb") as file:
            app_version = plistlib.load(file)["CFBundleShortVersionString"]
        result = subprocess.run(
            [str(desktop), str(helper), str(resources), str(task_dir),
             str(task_dir / "zcode-model.json"), app_version],
            env={**os.environ, "ELECTRON_RUN_AS_NODE": "1"},
            capture_output=True, text=True, timeout=45,
        )
        if result.returncode != 0:
            raise ValueError("account runtime failed")
        data = json.loads(result.stdout)
        if not isinstance(data, dict) or not Path(data["personal"]).is_file():
            raise ValueError("invalid account runtime result")
        # The headless rounds need the Desktop bundle version for the gateway's
        # official-client headers (User-Agent / X-ZCode-App-Version).
        data["app_version"] = app_version
        return data
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as err:
        raise SnowError(
            "agent_account_unavailable", "ZCode account preparation failed.",
            next_steps=("Verify the ZCode Desktop login and its connected Coding Plan;"
                        " Snow does not fall back to OpenAI or MiniMax.",),
        ) from err


def _app_version_env(prepared: dict[str, Any]) -> dict[str, str]:
    """The official-client version header environment for one headless round."""
    version = prepared.get("app_version")
    return {"ZCODE_APP_VERSION": str(version)} if version else {}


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
        prepared = _prepare_model(cjs, Path(scratch))
        proc = subprocess.Popen(
            argv,
            cwd=scratch,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            env={**os.environ, **_provider_env(cjs), "LC_ALL": "C",
                 "ZCODE_PERSONAL_PROVIDER_CONFIG_FILE": prepared["personal"],
                 **_app_version_env(prepared)},
        )
    except (OSError, SnowError) as err:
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
        selected = prepared["selection"]
        return True, (f"ping round completed (session {session_id}); "
                      f"{selected['source_provider']}/{selected['model']} "
                      f"reasoning={selected['reasoning']}; Start Plan: "
                      f"{prepared['start_status']}")
    detail = (stderr or stdout).decode("utf-8", errors="replace").strip()[-_STDERR_TAIL:]
    return False, detail or f"ping probe exited {proc.returncode} without a session"


def catalog() -> dict:
    """ZCode exposes no stable headless model catalog.

    The native CLI takes no ``--model`` argument and the account entitlement
    surfaces need Desktop state; the adapter pins each task's model through
    the account plans instead (see ``_prepare_model`` and the
    model-selection research document).
    """
    return zcode_catalog()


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

    runtime_directory: str | None = None

    def wait(self, timeout: float | None = None) -> int | None:
        result = super().wait(timeout)
        if result is not None and self.runtime_directory:
            shutil.rmtree(self.runtime_directory, ignore_errors=True)
            self.runtime_directory = None
        return result

    def stop(self, *, grace_s: float = 10.0) -> None:
        super().stop(grace_s=grace_s)
        if self.poll() is not None:
            self.wait(timeout=0)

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

    @staticmethod
    def _reject_selection(spec: AgentStartSpec) -> None:
        """A task-level selection has no native flag; keep the pin logic sole.

        Submission already rejects selections for zcode; this guards direct
        adapter use so a selection can never silently no-op here.
        """
        selection = spec.selection
        if selection is not None and not selection.is_empty():
            raise SnowError(
                "model_selection_unsupported",
                "ZCode pins each task's model from its account plans; a"
                " task-level provider/model/reasoning/fast selection is not"
                " accepted.",
                next_steps=(
                    "Resubmit without the selection options.",
                    "See docs/agent-delegation-research/model-selection.md for"
                    " the ZCode selection contract.",
                ),
            )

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
        prepared = _prepare_model(argv[1], spec.task_dir)
        env = {**_provider_env(argv[1], spec.env),
               "ZCODE_PERSONAL_PROVIDER_CONFIG_FILE": prepared["personal"],
               **_app_version_env(prepared)}
        try:
            proc = self._spawn_prepared(argv, replace(spec, env=env))
        except Exception:
            shutil.rmtree(prepared["directory"], ignore_errors=True)
            raise
        proc.runtime_directory = prepared["directory"]
        return proc

    def _spawn_prepared(self, argv: list[str], spec: AgentStartSpec) -> ZCodeProcess:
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
        self._reject_selection(spec)
        return self._spawn(self._argv(spec), spec)

    def resume(self, session_id: str, spec: AgentStartSpec) -> ZCodeProcess:
        """Continue the session; ``--resume`` needs the full session id."""
        self._reject_selection(spec)
        if not session_id:
            raise SnowError(
                "agent_session_missing",
                "Cannot resume without a native session id.",
                next_steps=("Let Snow start a fresh implement round instead.",),
            )
        if not (spec.task_dir / "zcode-model.json").is_file():
            raise SnowError(
                "agent_model_unknown", "This ZCode session has no recorded task model.",
                next_steps=("Check residual changes, then submit a new task"
                            " with account selection.",),
            )
        return self._spawn(self._argv(spec, session_id=session_id), spec)


Adapter = ZCodeAdapter
