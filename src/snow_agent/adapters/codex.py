"""Codex CLI adapter: the first delivered delegation target.

Launch contract (verified on 0.166.0/0.167.0; bypass flag required so delegated
runs match human full-access usage and are not trapped by workspace-write):
``codex exec --json --dangerously-bypass-approvals-and-sandbox
--skip-git-repo-check -C <project> --add-dir <task-dir> -`` with the prompt on
stdin (EOF right after), and
``codex exec resume <session_id> --json --skip-git-repo-check -`` for
continuation (resume rejects ``-C`` / sandbox flags and inherits the original
session policy). Both rounds pass ``--skip-git-repo-check`` without ``--trust``
(avoiding mutations to ``$CODEX_HOME/config.toml``), and startup directory-trust
prompts or errors seen before the first valid JSONL event are classified as
``workspace_trust_required`` without leaking raw stderr.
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
import subprocess
import time
from threading import Lock, Thread
from typing import Any

from ..core import platform_proc as pp
from ..core.agent_adapters import (
    AgentProcess,
    AgentStartSpec,
    ProbeResult,
    probe_binary,
    run_probe,
    version_check,
)
from ..core.errors import SnowError
from ..core.model_catalog import parse_codex_catalog
from ..core.model_selection import ModelSelection

AGENT_NAME = "codex"
_GRACE_S = 10.0
_STDERR_TAIL_BYTES = 8192
_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_TRUST_ERROR_MESSAGE = "Codex CLI requires directory trust before starting a session."
_TRUST_PROMPTS = (
    "do you trust the contents of this directory?",
    "do you trust the files in this folder?",
    "do you trust this workspace?",
    "do you trust the authors of the files in this folder?",
)
_TRUST_ERRORS = (
    "not inside a trusted directory",
    "is marked as untrusted. update its trust setting first",
    "untrusted projects must have their trust setting updated first",
    "workspace is not trusted",
    "workspace not trusted",
    "workspace trust required",
    "workspace trust is required",
    "directory is not trusted",
    "this folder is not trusted",
    "workspace is untrusted",
    "workspace_trust_required",
)


def _normalize_diag(text: str) -> str:
    return " ".join(_ANSI_RE.sub("", text).lower().split())


def _matches_trust_prompt(text: str) -> bool:
    normalized = _normalize_diag(text)
    return any(prompt in normalized for prompt in _TRUST_PROMPTS)


def _matches_trust_marker(text: str) -> bool:
    normalized = _normalize_diag(text)
    return any(marker in normalized for marker in (*_TRUST_PROMPTS, *_TRUST_ERRORS))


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
    """Check binary, version and subscription login state."""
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
    result.checks.append(version_check(version))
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
        self._lock = Lock()
        self._started = False
        self._stdout_diag = ""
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

    def _kill_process_group(self) -> None:
        pid = self.pid
        if pid:
            try:
                if pp.WINDOWS or os.getpgid(pid) == pid:
                    pp.signal_group(self._proc, pp.STOP_KILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        try:
            self._proc.kill()
        except OSError:
            pass

    def _record_trust_prompt_and_kill(self) -> bool:
        with self._lock:
            if self._started or self.startup_error is not None:
                return False
            self.startup_error = SnowError(
                "workspace_trust_required",
                _TRUST_ERROR_MESSAGE,
            )
        self._kill_process_group()
        return True

    def _handle_stdout_line(self, raw_line: bytes, diag_buf: bytes) -> bytes:
        text = raw_line.decode("utf-8", errors="replace").strip()
        if not text:
            return diag_buf
        try:
            event = json.loads(text)
        except json.JSONDecodeError:
            event = None
        if isinstance(event, dict):
            with self._lock:
                self._started = True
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
            return diag_buf
        with self._lock:
            started = self._started
        if not started and not text.startswith("{"):
            diag_buf = (diag_buf + raw_line + b"\n")[-_STDERR_TAIL_BYTES:]
            self._stdout_diag = diag_buf.decode("utf-8", errors="replace")
            if _matches_trust_prompt(self._stdout_diag):
                self._record_trust_prompt_and_kill()
        return diag_buf

    def _read_stdout(self) -> None:
        assert self._proc.stdout is not None
        stream = self._proc.stdout
        read_chunk = getattr(stream, "read1", stream.read)
        pending = bytearray()
        diag_buf = b""
        while True:
            try:
                chunk = read_chunk(_STDERR_TAIL_BYTES)
            except OSError:
                break
            if not chunk:
                break
            pending.extend(chunk)
            lines = pending.split(b"\n")
            pending = bytearray(lines.pop())
            for raw_line in lines:
                diag_buf = self._handle_stdout_line(raw_line, diag_buf)
            with self._lock:
                started = self._started
                has_error = self.startup_error is not None
            if (
                not started
                and not has_error
                and pending
                and not pending.lstrip().startswith(b"{")
            ):
                candidate = (diag_buf + bytes(pending))[-_STDERR_TAIL_BYTES:].decode(
                    "utf-8", errors="replace"
                )
                if _matches_trust_prompt(candidate):
                    self._stdout_diag = candidate
                    self._record_trust_prompt_and_kill()
                    return
        if pending:
            diag_buf = self._handle_stdout_line(bytes(pending), diag_buf)
        with self._lock:
            started = self._started
        if not started:
            self._stdout_diag = diag_buf.decode("utf-8", errors="replace")

    def _read_stderr(self) -> None:
        assert self._proc.stderr is not None
        stream = self._proc.stderr
        read_chunk = getattr(stream, "read1", stream.read)
        tail = b""
        while True:
            try:
                chunk = read_chunk(_STDERR_TAIL_BYTES)
            except OSError:
                break
            if not chunk:
                break
            tail = (tail + chunk)[-_STDERR_TAIL_BYTES:]
            decoded = tail.decode("utf-8", errors="replace")
            self.stderr_tail = decoded
            with self._lock:
                started = self._started
                has_error = self.startup_error is not None
            if not started and not has_error and _matches_trust_prompt(decoded):
                self._record_trust_prompt_and_kill()
                return

    def poll(self) -> int | None:
        return self._proc.poll()

    def wait(self, timeout: float | None = None) -> int | None:
        try:
            self.exit_code = self._proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None
        for thread in self._threads:
            thread.join(timeout=5)
        with self._lock:
            if self.startup_error is None and not self._started:
                combined = f"{self.stderr_tail}\n{self._stdout_diag}"
                if _matches_trust_marker(combined):
                    self.startup_error = SnowError(
                        "workspace_trust_required",
                        _TRUST_ERROR_MESSAGE,
                    )
        return self.exit_code

    def group_alive(self) -> bool:
        """True while any member of the agent process group exists."""
        pgid = self.pgid
        if pgid is None:
            return False
        try:
            pp.signal_group(self._proc, 0)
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
        for sig in (pp.STOP_TERM, pp.STOP_KILL):
            try:
                pp.signal_group(self._proc, sig)
            except (ProcessLookupError, PermissionError):
                break
            deadline = time.monotonic() + (grace_s if sig == pp.STOP_TERM else 5)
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
            proc = pp.spawn_managed(
                argv,
                cwd=str(spec.cwd),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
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
            "--skip-git-repo-check",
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
            "--skip-git-repo-check",
            "-",
        ]
        return self._spawn(argv, spec)


Adapter = CodexAdapter
