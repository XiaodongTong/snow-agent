"""Codex CLI adapter: the first delivered delegation target.

Launch contract (verified on 0.166.0/0.167.0; bypass flag required so delegated
runs match human full-access usage and are not trapped by workspace-write):
``codex exec --json --dangerously-bypass-approvals-and-sandbox -C <project>
--add-dir <task-dir> -`` with the prompt on stdin (EOF right after), and
``codex exec resume <session_id> --json -`` for continuation (resume rejects
``-C`` / sandbox flags and inherits the original session policy).
``turn.completed`` + exit 0 only mean "the turn ended"; business success is
decided by the workflow core, never here. A task-level model selection adds
``-m <model>``, ``-c model_reasoning_effort='<level>'`` and optionally
``-c model_provider='<id>'`` / ``-c service_tier='priority'`` (the fast tier)
to start and resume alike; the rollout's ``turn_context`` records the model
and effort that actually took effect.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import time
from threading import Thread
from typing import Any

from ..core.agent_adapters import (
    AgentProcess,
    AgentStartSpec,
    ProbeResult,
    probe_binary,
    run_probe,
)
from ..core.errors import SnowError
from ..core.model_catalog import parse_codex_catalog
from ..core.model_selection import ModelSelection

AGENT_NAME = "codex"
ACCEPTED_VERSIONS = (("0", "166"), ("0", "167"))
_GRACE_S = 10.0
_STDERR_TAIL_BYTES = 8192


def _version_supported(version: str) -> tuple[bool, str]:
    match = re.match(r"^codex-cli\s+(\d+)\.(\d+)\.", version)
    if not match:
        return False, f"unrecognized version output: {version.strip()!r}"
    pair = (match.group(1), match.group(2))
    if pair in ACCEPTED_VERSIONS:
        return True, ""
    return (
        False,
        f"version {pair[0]}.{pair[1]}.x is outside the verified baseline"
        " (0.166.x/0.167.x); upgrade acceptance has not been run for it",
    )


def _config_model_keys() -> dict[str, Any]:
    """The model-related keys of the user config (never credential material).

    This is exactly what the CLI resolves when ``-m`` / ``-c`` are omitted,
    so it doubles as the catalog's default block.
    """
    from pathlib import Path

    import tomllib

    home = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    try:
        with (Path(home) / "config.toml").open("rb") as handle:
            data = tomllib.load(handle)
    except (OSError, ValueError):
        return {}
    return {
        key: data[key]
        for key in ("model", "model_provider", "model_reasoning_effort")
        if isinstance(data.get(key), str)
    }


def catalog() -> dict[str, Any]:
    """The account's model catalog (``codex debug models``) plus the config default.

    Raises nothing beyond :class:`SnowError` for a missing binary; a catalog
    that cannot be read or parsed propagates as ``agent_catalog_unavailable``
    so callers can fall back to pass-through validation.
    """
    binary, reason = probe_binary("codex")
    if binary is None:
        raise SnowError(
            "agent_binary_missing",
            f"Cannot read the codex model catalog: {reason}.",
            next_steps=("Install the Codex CLI or add it to PATH on this device.",),
        )
    raw = run_probe([binary, "debug", "models"])
    if raw.returncode != 0:
        raise SnowError(
            "agent_catalog_unavailable",
            f"codex debug models exited {raw.returncode}.",
            next_steps=(raw.stderr.strip()[-400:] or "Check the codex installation.",),
        )
    try:
        payload = json.loads(raw.stdout)
    except json.JSONDecodeError as err:
        raise SnowError(
            "agent_catalog_unavailable",
            "codex debug models did not return JSON.",
            next_steps=("Check the codex version on this device.",),
        ) from err
    return parse_codex_catalog(payload, _config_model_keys())


def _entry_for(catalog: dict[str, Any], model: str) -> dict[str, Any] | None:
    for provider in catalog.get("providers") or []:
        for entry in provider.get("models") or []:
            if entry.get("model") == model:
                return entry
    return None


def validate_selection(selection: ModelSelection) -> None:
    """Reject a selection the live catalog cannot serve; pass through otherwise.

    A catalog that cannot be read (older CLI, scripted fake) is not an
    error: the native CLI reports unknown values itself, so only readable
    catalogs may veto a value here.
    """
    if selection.is_empty() or not (selection.model or selection.provider):
        return
    try:
        data = catalog()
    except SnowError:
        return
    if selection.model:
        entry = _entry_for(data, selection.model)
        if entry is None:
            raise _invalid(selection, f"model {selection.model!r} is not in the catalog")
        levels = entry.get("reasoning") or []
        if selection.reasoning and levels and selection.reasoning not in levels:
            raise _invalid(
                selection,
                f"model {selection.model!r} does not offer reasoning"
                f" {selection.reasoning!r}",
            )
    if selection.fast and not data.get("fast_supported"):
        raise _invalid(selection, "this catalog does not expose the fast tier")


def _invalid(selection: ModelSelection, why: str) -> SnowError:
    return SnowError(
        "agent_model_invalid",
        f"The codex model selection was rejected: {why}.",
        next_steps=(
            "Run 'snow-agent delegate models --agent codex' for the values"
            " this device's account offers.",
        ),
        details=selection.to_json(),
    )


def selection_args(selection: ModelSelection) -> list[str]:
    """The exec/resume arguments that apply one task model selection.

    Values ride as ``-c key='value'`` config overrides (TOML literal
    strings); the fast tier is the catalog's ``priority`` service tier.
    """
    argv: list[str] = []
    if selection.provider:
        argv += ["-c", f"model_provider='{selection.provider}'"]
    if selection.model:
        argv += ["-m", selection.model]
    if selection.reasoning:
        argv += ["-c", f"model_reasoning_effort='{selection.reasoning}'"]
    if selection.fast:
        argv += ["-c", "service_tier='priority'"]
    return argv


def probe() -> ProbeResult:
    """Check binary, verified version baseline and subscription login state."""
    result = ProbeResult(agent=AGENT_NAME, available=True)
    binary, reason = probe_binary("codex")
    if binary is None:
        result.available = False
        result.unavailable_reason = reason
        result.checks.append({"name": "binary", "result": "fail", "detail": reason})
        return result
    result.checks.append({"name": "binary", "result": "pass", "detail": binary})
    try:
        version = run_probe([binary, "--version"]).stdout
    except (subprocess.TimeoutExpired, OSError) as err:
        result.available = False
        reason = f"codex --version failed: {err}"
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
        login = run_probe([binary, "login", "status"])
        logged_in = login.returncode == 0
        detail = (
            "subscription login active"
            if logged_in
            else login.stdout.strip() or login.stderr.strip()
        )
    except (subprocess.TimeoutExpired, OSError) as err:
        logged_in = False
        detail = f"codex login status failed: {err}"
    result.checks.append(
        {"name": "login", "result": "pass" if logged_in else "fail", "detail": detail[-400:]}
    )
    if not logged_in:
        result.available = False
        result.unavailable_reason = "codex is not logged in; run 'codex login' on this device"
    return result


class CodexProcess(AgentProcess):
    """One ``codex exec`` round: owns the process group and its stdout feed."""

    def __init__(self, proc: subprocess.Popen[bytes], argv_label: str) -> None:
        super().__init__()
        self._proc = proc
        self._argv_label = argv_label
        self.stderr_tail = ""
        self.exit_code: int | None = None
        self._threads = [
            Thread(target=self._read_stdout, daemon=True),
            Thread(target=self._read_stderr, daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    @property
    def pid(self) -> int | None:
        return self._proc.pid

    @property
    def pgid(self) -> int | None:
        return self._proc.pid if self._proc.pid else None

    def _read_stdout(self) -> None:
        assert self._proc.stdout is not None
        for line in self._proc.stdout:
            text = line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                event = json.loads(text)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if kind == "thread.started":
                thread_id = event.get("thread_id")
                if isinstance(thread_id, str) and thread_id:
                    self.session_id = thread_id
            elif kind in ("turn.completed", "turn.failed"):
                payload: dict[str, Any] = {"type": kind}
                if kind == "turn.failed":
                    payload["error"] = event.get("error")
                self.events.put(payload)
            else:
                self.events.put({"type": "event", "kind": kind})

    def _read_stderr(self) -> None:
        assert self._proc.stderr is not None
        data = self._proc.stderr.read() or b""
        try:
            self.stderr_tail = data[-_STDERR_TAIL_BYTES:].decode("utf-8", errors="replace")
        except Exception:
            self.stderr_tail = ""

    def poll(self) -> int | None:
        return self._proc.poll()

    def wait(self, timeout: float | None = None) -> int | None:
        try:
            self.exit_code = self._proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None
        for thread in self._threads:
            thread.join(timeout=5)
        return self.exit_code

    def group_alive(self) -> bool:
        """True while any member of the agent process group exists."""
        pgid = self.pgid
        if pgid is None:
            return False
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def stop(self, *, grace_s: float = _GRACE_S) -> None:
        """Graceful SIGTERM to the group, then SIGKILL; verify it is gone."""
        pgid = self.pgid
        if pgid is None:
            return
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(pgid, sig)
            except (ProcessLookupError, PermissionError):
                break
            deadline = time.monotonic() + (grace_s if sig == signal.SIGTERM else 5)
            while time.monotonic() < deadline:
                if self._proc.poll() is not None and not self.group_alive():
                    self.exit_code = self._proc.returncode
                    return
                time.sleep(0.2)
        try:
            self.exit_code = self._proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass

    def join(self, timeout: float = 5.0) -> None:
        for thread in self._threads:
            thread.join(timeout=timeout)


class CodexAdapter:
    """Launch and resume Codex CLI rounds with the verified argument set."""

    def __init__(self, binary: str | None = None) -> None:
        self._binary = binary

    def _resolve_binary(self) -> str:
        if self._binary:
            return self._binary
        binary, reason = probe_binary("codex")
        if binary is None:
            raise SnowError(
                "agent_binary_missing",
                f"Cannot start codex: {reason}.",
                next_steps=("Install the Codex CLI or add it to PATH on this device.",),
            )
        return binary

    def _spawn(self, argv: list[str], spec: AgentStartSpec) -> CodexProcess:
        env = {**os.environ, **spec.env}
        try:
            proc = subprocess.Popen(
                argv,
                cwd=str(spec.cwd),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
                env=env,
            )
        except OSError as err:
            raise SnowError(
                "agent_start_failed",
                f"Starting codex failed: {err}",
                next_steps=("Check the codex installation on this device.",),
            ) from err
        assert proc.stdin is not None
        try:
            proc.stdin.write(spec.prompt.encode("utf-8"))
            proc.stdin.flush()
        except OSError:
            pass  # agent died immediately; the observer path reports it
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass
        return CodexProcess(proc, argv_label=argv[0])

    def start(self, spec: AgentStartSpec) -> CodexProcess:
        """Fresh session with approvals and sandbox fully bypassed."""
        selection = spec.selection or ModelSelection()
        validate_selection(selection)
        binary = self._resolve_binary()
        argv = [
            binary,
            "exec",
            "--json",
            *selection_args(selection),
            "--dangerously-bypass-approvals-and-sandbox",
            "-C",
            str(spec.cwd),
            "--add-dir",
            str(spec.task_dir),
            "-",
        ]
        return self._spawn(argv, spec)

    def resume(self, session_id: str, spec: AgentStartSpec) -> CodexProcess:
        """Continue the same session; resume inherits the original bypass policy."""
        if not session_id:
            raise SnowError(
                "agent_session_missing",
                "Cannot resume without a native session id.",
                next_steps=("Let Snow start a fresh implement round instead.",),
            )
        selection = spec.selection or ModelSelection()
        validate_selection(selection)
        binary = self._resolve_binary()
        argv = [
            binary,
            "exec",
            "resume",
            session_id,
            "--json",
            *selection_args(selection),
            "-",
        ]
        return self._spawn(argv, spec)


Adapter = CodexAdapter
