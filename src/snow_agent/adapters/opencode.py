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
from ..core.model_catalog import parse_opencode_catalog
from ..core.model_selection import ModelSelection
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


def catalog() -> dict:
    """The provider/model catalog (``opencode models --verbose``).

    Variants are the reasoning strengths. Raises ``agent_catalog_unavailable``
    when the CLI is missing or the listing cannot be parsed; validators treat
    that as pass-through.
    """
    binary, reason = probe_binary("opencode")
    if binary is None:
        raise SnowError(
            "agent_binary_missing",
            f"Cannot read the opencode model catalog: {reason}.",
            next_steps=("Install the OpenCode CLI or add it to PATH on this device.",),
        )
    raw = run_probe([binary, "models", "--verbose"])
    if raw.returncode != 0:
        raise SnowError(
            "agent_catalog_unavailable",
            f"opencode models --verbose exited {raw.returncode}.",
            next_steps=(raw.stderr.strip()[-400:] or "Check the opencode installation.",),
        )
    try:
        config = json.loads(run_probe([binary, "debug", "config"]).stdout)
    except Exception:  # noqa: BLE001 - the config default block is best-effort
        config = {}
    config_model = config.get("model") if isinstance(config, dict) else None
    if not isinstance(config_model, str):
        config_model = None
    parsed = parse_opencode_catalog(raw.stdout, config_model)
    if not parsed["providers"]:
        raise SnowError(
            "agent_catalog_unavailable",
            "opencode models --verbose returned no parsable model entries.",
            next_steps=("Run 'opencode models' on this device and check its output.",),
        )
    return parsed


def _composite(selection: ModelSelection) -> str | None:
    """The ``provider/model`` composite ``-m`` consumes, when one is selected."""
    if not selection.model:
        return None
    if selection.provider and "/" not in selection.model:
        return f"{selection.provider}/{selection.model}"
    return selection.model


def validate_selection(selection: ModelSelection) -> None:
    """Strict when the provider is in the catalog, pass-through otherwise.

    Catalog-unknown providers may be declared in the user config (they
    resolve at run time), so only known providers get their models and
    variants vetoed here; OpenCode's native provider errors are otherwise
    opaque ``UnknownError``s that would cost a whole round to discover.
    """
    composite = _composite(selection)
    if composite is None:
        return
    try:
        data = catalog()
    except SnowError:
        return
    provider, _, model = composite.partition("/")
    group = next(
        (item for item in data["providers"] if item["provider"] == provider),
        None,
    )
    if group is None:
        return  # config-declared provider; resolved by opencode itself
    entry = next((item for item in group["models"] if item["model"] == model), None)
    if entry is None:
        raise _invalid(selection, f"{provider}/{model} is not in the catalog")
    variants = entry.get("reasoning") or []
    if selection.reasoning and variants and selection.reasoning not in variants:
        raise _invalid(
            selection,
            f"{composite} does not offer the variant {selection.reasoning!r}",
        )


def _invalid(selection: ModelSelection, why: str) -> SnowError:
    return SnowError(
        "agent_model_invalid",
        f"The opencode model selection was rejected: {why}.",
        next_steps=(
            "Run 'snow-agent delegate models --agent opencode' for the"
            " provider/model/variant values this device offers.",
        ),
        details=selection.to_json(),
    )


def selection_args(selection: ModelSelection) -> list[str]:
    """``-m provider/model`` plus ``--variant <reasoning>`` when selected."""
    argv: list[str] = []
    composite = _composite(selection)
    if composite is not None:
        argv += ["-m", composite]
    if selection.reasoning:
        argv += ["--variant", selection.reasoning]
    return argv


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
        selection = spec.selection or ModelSelection()
        validate_selection(selection)
        binary = self._resolve_binary()
        return self._spawn(
            [binary, "run", *selection_args(selection), "--format", "json", "--auto"], spec
        )

    def resume(self, session_id: str, spec: AgentStartSpec) -> OpenCodeProcess:
        """Continue the same session with ``-s <session-id>`` and ``--auto``."""
        if not session_id:
            raise SnowError(
                "agent_session_missing",
                "Cannot resume without a native session id.",
                next_steps=("Let Snow start a fresh implement round instead.",),
            )
        selection = spec.selection or ModelSelection()
        validate_selection(selection)
        binary = self._resolve_binary()
        return self._spawn(
            [
                binary,
                "run",
                "-s",
                session_id,
                *selection_args(selection),
                "--format",
                "json",
                "--auto",
            ],
            spec,
        )


Adapter = OpenCodeAdapter
