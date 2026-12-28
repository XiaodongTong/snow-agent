"""OpenCode CLI adapter for delegated execution.

Launch contract (verified on 1.18.x/1.19.x and 2.5.1):
``opencode run --format json --auto`` with the prompt on stdin; resume is
``opencode run -s <session-id> --format json --auto``. ``--auto`` auto-approves
permissions that are not explicitly denied so delegated runs match human
full-access usage (``ask`` rules otherwise auto-reject in headless). The NDJSON
stream carries ``sessionID`` on every line; exit 0 only means the turn ended
and exit 1 with ``Error:`` on stderr marks infrastructure failure — business
success is decided by the workflow core, never here.

Since 2.x the turn runs in OpenCode's background service and every CLI command
is a client of it. The ``run`` client forwards SIGTERM as a session interrupt
and exits once the service acknowledged it, but a client that dies without
handling the signal leaves the turn running, so a stop interrupts the native
session again once the process group is gone. A cold service takes minutes to
answer its first clients; service-backed calls wait for it instead of
reporting the target unavailable.

Surfaces are chosen by capability, never by version number: model ids come
from ``opencode models``, variant keys from ``opencode api model.list``
(``models --verbose`` before 2.x), and a reasoning strength rides as
``-m provider/model#variant`` unless ``run --help`` still lists ``--variant``.

No explicit ``-m`` model flag is passed without a task selection: with
credentials present the CLI selects an authenticated model; the probe rejects
the no-credentials state explicitly because OpenCode would silently fall back
to an anonymous free model.
"""

from __future__ import annotations

import json
import re
from typing import Any

from ..core import platform_proc as pp
from ..core.agent_adapters import (
    AgentStartSpec,
    ProbeResult,
    probe_binary,
    run_probe,
    version_check,
)
from ..core.errors import SnowError
from ..core.model_catalog import (
    build_opencode_catalog,
    opencode_default,
    parse_opencode_listing,
    parse_opencode_model_list,
    parse_opencode_models_verbose,
)
from ..core.model_selection import ModelSelection
from ._process import JsonlProcess, spawn_jsonl_agent

AGENT_NAME = "opencode"
STOP_SEQUENCE = ((pp.STOP_TERM, 10.0), (pp.STOP_KILL, 5.0))
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
# A cold background service takes minutes to answer its first clients (about
# two minutes from spawn to warm on 2.5.1).
SERVICE_TIMEOUT_S = 240.0
_INTERRUPT_TIMEOUT_S = 15.0
_INSTALL = "Install the OpenCode CLI or add it to PATH on this device."


def _require_binary(action: str) -> str:
    binary, reason = probe_binary("opencode")
    if binary is None:
        raise SnowError(
            "agent_binary_missing",
            f"Cannot {action}: {reason}.",
            next_steps=(_INSTALL,),
        )
    return binary


def _credentials_count(output: str) -> int:
    """Stored credentials: ``N credentials`` before 2.x, an integration table since."""
    text = _ANSI_RE.sub("", output)
    match = re.search(r"(\d+) credential", text)
    if match:
        return int(match.group(1))
    return sum(1 for line in text.splitlines() if line.rstrip().endswith("stored"))


def _documented(config: object, key: str) -> object:
    """One key of the config document: the 1.x object or inside a 2.x source list."""
    if isinstance(config, dict):
        return config.get(key)
    if isinstance(config, list):
        for source in config:
            info = source.get("info") if isinstance(source, dict) else None
            if isinstance(info, dict) and key in info:
                return info[key]
    return None


def _permission_summary(config_output: str) -> str:
    """Summarize configured permission rules for probe detail only.

    Availability no longer depends on this: Snow always launches with ``--auto``,
    which auto-approves ``ask`` rules (explicit ``deny`` still applies). Only
    the permission rules are read out; provider documents can carry
    credentials and never reach the detail.
    """
    try:
        config = json.loads(config_output)
    except json.JSONDecodeError:
        return "could not parse 'opencode debug config' output"
    permission = _documented(config, "permission")
    if permission is None:
        return "no permission configuration found (defaults to ask; --auto covers it)"
    if isinstance(permission, str):
        return f"permission: {permission}; launch uses --auto"
    if isinstance(permission, dict):
        rules = json.dumps(permission, ensure_ascii=False)
        return f"permission rules: {rules}; launch uses --auto"
    return "unrecognized permission configuration shape; launch uses --auto"


def _api(binary: str, operation: str) -> dict[str, Any] | None:
    """Answer one ``opencode api`` operation; ``None`` when this CLI has no such surface."""
    try:
        raw = run_probe([binary, "api", operation], timeout_s=SERVICE_TIMEOUT_S)
    except Exception:  # noqa: BLE001 - an optional surface, never a hard failure
        return None
    if raw.returncode != 0:
        return None
    try:
        payload = json.loads(raw.stdout)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def _current_default(binary: str) -> dict[str, Any] | None:
    """The model ``run`` uses without ``-m``, as the service resolves it."""
    payload = _api(binary, "model.default")
    data = payload.get("data") if payload else None
    if not isinstance(data, dict):
        return None
    provider, model = data.get("providerID"), data.get("id")
    if isinstance(provider, str) and isinstance(model, str):
        return opencode_default(f"{provider}/{model}")
    return None


def _legacy_default(binary: str) -> dict[str, Any] | None:
    try:
        config = json.loads(
            run_probe([binary, "debug", "config"], timeout_s=SERVICE_TIMEOUT_S).stdout
        )
    except Exception:  # noqa: BLE001 - the config default block is best-effort
        return None
    model = _documented(config, "model")
    return opencode_default(model) if isinstance(model, str) else None


def _variant_entries(
    binary: str,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any] | None, str]:
    """Variant keys per model, the default model and the listing's source command."""
    payload = _api(binary, "model.list")
    if payload is not None:
        source = "opencode models + opencode api model.list"
        return parse_opencode_model_list(payload), _current_default(binary), source
    try:
        verbose = run_probe([binary, "models", "--verbose"], timeout_s=SERVICE_TIMEOUT_S)
    except Exception:  # noqa: BLE001 - no verbose listing means no variant keys
        verbose = None
    if verbose is not None and verbose.returncode == 0:
        source = "opencode models --verbose"
        return parse_opencode_models_verbose(verbose.stdout), _legacy_default(binary), source
    return {}, None, "opencode models"


def catalog() -> dict:
    """The provider/model catalog; variants are the reasoning strengths.

    Raises ``agent_catalog_unavailable`` when the CLI is missing or the
    listing cannot be read; validators treat that as pass-through. The raw
    ``model.list`` payload carries provider credentials, so only ids and
    variant keys leave :func:`parse_opencode_model_list`.
    """
    binary = _require_binary("read the opencode model catalog")
    try:
        listing = run_probe([binary, "models"], timeout_s=SERVICE_TIMEOUT_S)
    except Exception as err:  # noqa: BLE001 - reported as an unavailable catalog
        listing = None
        detail = f"{err}; the background service may still be starting"
    if listing is not None:
        detail = listing.stderr.strip()[-400:] if listing.returncode else ""
    if listing is None or listing.returncode != 0:
        raise SnowError(
            "agent_catalog_unavailable",
            "opencode models did not return a listing.",
            next_steps=(
                detail or "Check the output of 'opencode models' on this device.",
            ),
        )
    variants, default, source = _variant_entries(binary)
    entries = {
        composite: variants.get(composite, {})
        for composite in parse_opencode_listing(listing.stdout)
    }
    if not entries:
        raise SnowError(
            "agent_catalog_unavailable",
            "opencode models returned no provider/model entries.",
            next_steps=("Run 'opencode models' on this device and check its output.",),
        )
    return build_opencode_catalog(entries, default, source_command=source)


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


def _variant_flag(binary: str) -> bool:
    """Whether ``run`` still takes ``--variant`` (before 2.x) instead of ``#variant``.

    Read from the CLI's own help rather than a version baseline, so an
    upgrade that moves the flag needs no adapter change.
    """
    try:
        return "--variant" in run_probe([binary, "run", "--help"]).stdout
    except Exception:  # noqa: BLE001 - the ``#variant`` syntax is the default
        return False


def selection_args(selection: ModelSelection, *, variant_flag: bool = False) -> list[str]:
    """``-m provider/model`` plus the reasoning strength when one is selected.

    The strength is a ``#variant`` suffix on the model id, or ``--variant
    <key>`` for a CLI whose help still lists that flag.
    """
    argv: list[str] = []
    composite = _composite(selection)
    if composite is not None:
        if selection.reasoning and not variant_flag:
            composite = f"{composite}#{selection.reasoning}"
        argv += ["-m", composite]
    if selection.reasoning and variant_flag:
        argv += ["--variant", selection.reasoning]
    return argv


def _launch_selection(binary: str, selection: ModelSelection) -> list[str]:
    variant_flag = bool(selection.reasoning) and _variant_flag(binary)
    return selection_args(selection, variant_flag=variant_flag)


def interrupt_session(session_id: str | None) -> None:
    """Best-effort interrupt of a session that may still run in the service.

    Idempotent on the service side (an idle session answers
    ``interrupted: false``); failures are ignored because the process group
    is already gone and before 2.x, where the group owns the turn, the CLI
    has no ``api`` command at all.
    """
    if not session_id:
        return
    binary, _reason = probe_binary("opencode")
    if binary is None:
        return
    try:
        run_probe(
            [binary, "api", "session.interrupt", "--param", f"sessionID={session_id}"],
            timeout_s=_INTERRUPT_TIMEOUT_S,
        )
    except Exception:  # noqa: BLE001 - best effort once the group is gone
        return


def probe() -> ProbeResult:
    """Check binary, version, stored credentials and the permission configuration."""
    result = ProbeResult(agent=AGENT_NAME, available=True)
    binary, reason = probe_binary("opencode")
    if binary is None:
        result.available = False
        result.unavailable_reason = reason
        result.checks.append({"name": "binary", "result": "fail", "detail": reason})
        return result
    result.checks.append({"name": "binary", "result": "pass", "detail": binary})
    try:
        version = run_probe([binary, "--version"], timeout_s=SERVICE_TIMEOUT_S).stdout
    except Exception as err:  # noqa: BLE001 - probe reports, never raises
        result.available = False
        reason = f"opencode --version failed: {err}"
        result.unavailable_reason = reason
        result.checks.append({"name": "version", "result": "fail", "detail": reason})
        return result
    result.checks.append(version_check(version))
    try:
        auth = run_probe([binary, "auth", "list"], timeout_s=SERVICE_TIMEOUT_S)
    except Exception as err:  # noqa: BLE001 - probe reports, never raises
        auth = None
        detail = f"opencode auth list failed: {err}"
    if auth is not None:
        credentials = _credentials_count(auth.stdout + auth.stderr)
        detail = f"{credentials} stored credential(s)"
        if auth.returncode != 0 and not credentials:
            detail = (auth.stderr or auth.stdout).strip()[-400:] or detail
    else:
        credentials = 0
    result.checks.append(
        {"name": "credentials", "result": "pass" if credentials else "fail", "detail": detail}
    )
    if not credentials:
        result.available = False
        result.unavailable_reason = (
            "opencode has no stored credentials; without them it silently routes"
            " tasks to an anonymous free model. Run 'opencode login' on this device."
            if auth is not None and auth.returncode == 0
            else f"opencode credentials could not be read: {detail}; check the"
            " background service with 'opencode service status' on this device."
        )
        return result
    try:
        config = run_probe([binary, "debug", "config"], timeout_s=SERVICE_TIMEOUT_S)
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

    def stop(self, *, grace_s: float = 10.0) -> None:
        session_id = self.session_id
        super().stop(grace_s=grace_s)
        interrupt_session(session_id)


settle_session = interrupt_session


class OpenCodeAdapter:
    """Launch and resume OpenCode CLI rounds."""

    def __init__(self, binary: str | None = None) -> None:
        self._binary = binary

    def _resolve_binary(self) -> str:
        if self._binary:
            return self._binary
        return _require_binary("start opencode")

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
            [binary, "run", *_launch_selection(binary, selection), "--format", "json", "--auto"],
            spec,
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
                *_launch_selection(binary, selection),
                "--format",
                "json",
                "--auto",
            ],
            spec,
        )


Adapter = OpenCodeAdapter
