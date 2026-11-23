"""ZCode Desktop bundled CLI (``zcode.cjs``) adapter for delegated execution.

Launch contract (research-verified on 0.17.1 and 0.18.0,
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

import hashlib
import json
import os
import platform
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..core.agent_adapters import (
    AgentStartSpec,
    ProbeResult,
    probe_binary,
    run_probe,
)
from ..core.errors import SnowError
from ..core.model_catalog import parse_zcode_catalog
from ._process import JsonlProcess, spawn_jsonl_agent

AGENT_NAME = "zcode"
ACCEPTED_VERSIONS = (("0", "17"), ("0", "18"))
STOP_SEQUENCE = ((signal.SIGTERM, 10.0), (signal.SIGKILL, 5.0))
# Deployment parameter for non-bundle installs (and tests): an explicit
# override wins even when it points at a missing file, so a wrong value fails
# loudly instead of silently falling back to a different CLI.
CJS_OVERRIDE_ENV = "SNOW_ZCODE_CJS_PATH"
BUILTIN_PROVIDER_ENV = "ZCODE_BUILTIN_PROVIDER_CONFIG_FILE"
_DEFAULT_ENDPOINT_ORIGIN = "https://zcode.z.ai"
_RETIRED_BUILTIN_PROVIDER = "builtin:zapi"
_RELEASE_TARGET = {"darwin": "darwin", "linux": "linux", "win32": "windows"}
_RELEASE_ARCH = {"x64": "x86_64", "arm64": "aarch64"}
BUNDLE_CANDIDATES = (
    "/Applications/ZCode.app/Contents/Resources/glm/zcode.cjs",
    "~/Applications/ZCode.app/Contents/Resources/glm/zcode.cjs",
)
STATE_DIR_RELATIVE = "~/.zcode/v2"
PING_PROMPT = "只回复一个词：ping。不要做任何其他事。"
NOTE = "zcode headless; Start Plan preferred, then connected Coding Plan; no personal fallback"
_PING_TIMEOUT_S = 60.0
_STDERR_TAIL = 400
_STDOUT_TAIL_BYTES = 8192

# Gateway credential-expiry signatures (e.g. BigModel / Z.ai HTTP 401 code 1003:
# "Authorization Token已过期"). Kept strict so quota errors (2056), invalid
# tokens (1002), or unrelated failures stay ordinary agent failures.
_CREDENTIAL_EXPIRED_PATTERNS = (
    re.compile(r"authorization\s+token\s*(?:已|is\s+)?(?:过期|expired)", re.IGNORECASE),
    re.compile(
        r"\b1003\b.{0,120}(?:authorization|token|过期|expired)"
        r"|(?:authorization|token|过期|expired).{0,120}\b1003\b",
        re.IGNORECASE | re.DOTALL,
    ),
)


def is_credential_expired_error(*texts: str) -> bool:
    """True when CLI failure diagnostics match a ZCode gateway token expiry."""
    combined = "\n".join(text for text in texts if text)
    if not combined:
        return False
    return any(pattern.search(combined) for pattern in _CREDENTIAL_EXPIRED_PATTERNS)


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


def _discover_builtin_provider_file(cjs: str) -> Path | None:
    """Locate the bundled ``zcode-builtin.json`` without modifying any state.

    An explicit override wins, including when the file is missing: callers
    must not silently substitute a different catalog. This path is the CLI's
    bundled release, not the versioned effective cache.
    """
    explicit = os.environ.get(BUILTIN_PROVIDER_ENV, "").strip()
    if explicit:
        path = Path(explicit).expanduser()
        return path if path.is_file() else None
    return _bundled_provider_file(cjs)


def _bundled_provider_file(cjs: str) -> Path | None:
    root = Path(cjs).expanduser().resolve().parent
    for candidate in (
        root / "provider" / "zcode-builtin.json",
        root.parent / "config" / "provider" / "zcode-builtin.json",
    ):
        if candidate.is_file():
            return candidate
    return None


def _node_arch() -> str:
    machine = platform.machine().lower()
    if machine in {"arm64", "aarch64"}:
        return "arm64"
    if machine in {"x86_64", "amd64", "x64"}:
        return "x64"
    if machine in {"i386", "i686", "x86", "ia32"}:
        return "ia32"
    return machine


def _client_platform() -> str:
    """Match ZCode ``resolveClientConfigPlatform`` (``darwin-aarch64`` on Apple Silicon)."""
    full = os.environ.get("ZCODE_TEST_CLIENT_CONFIG_PLATFORM", "").strip()
    if full:
        return full
    node_arch = _node_arch()
    target = os.environ.get("ZCODE_TEST_RELEASE_TARGET", "").strip() or _RELEASE_TARGET.get(
        sys.platform, sys.platform
    )
    arch = os.environ.get("ZCODE_TEST_RELEASE_ARCH", "").strip() or _RELEASE_ARCH.get(
        node_arch, node_arch
    )
    return f"{target}-{arch}"


def _path_segment(value: str) -> str | None:
    text = value.strip()
    if not text or text in {".", ".."} or "/" in text or "\\" in text:
        return None
    return text


def _normalize_origin(value: str) -> str | None:
    """Match ``new URL(value).origin`` for http(s) endpoints."""
    try:
        parts = urlsplit(value.strip())
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return None
    host = parts.hostname.lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = parts.port
    default_port = (parts.scheme == "https" and port == 443) or (
        parts.scheme == "http" and port == 80
    )
    if port is None or default_port:
        return f"{parts.scheme}://{host}"
    return f"{parts.scheme}://{host}:{port}"


def _endpoint_key(origin: str) -> str | None:
    normalized = _normalize_origin(origin)
    if normalized is None:
        return None
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:32]
    return f"endpoint-{digest}"


def _active_provider_file(app_version: str | None, settings: dict[str, Any]) -> Path | None:
    platform_segment = _path_segment(_client_platform())
    version = _path_segment(app_version or "")
    if platform_segment is None or version is None:
        return None
    raw = settings.get("zcodeEndpointOrigin")
    origin = raw.strip() if isinstance(raw, str) and raw.strip() else _DEFAULT_ENDPOINT_ORIGIN
    key = _endpoint_key(origin)
    if key is None:
        return None
    return (
        _state_dir()
        / "runtime"
        / "provider"
        / platform_segment
        / version
        / key
        / "zcode-builtin.json"
    )


def _strict_release(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    if set(data) - {"schemaVersion", "revision", "config"}:
        return False
    revision = data.get("revision")
    if (
        data.get("schemaVersion") != 1
        or isinstance(revision, bool)
        or not isinstance(revision, int)
        or revision < 0
    ):
        return False
    config = data.get("config")
    if not isinstance(config, dict) or set(config) - {"providerConfigRules", "modelConfigRules"}:
        return False
    if "providerConfigRules" not in config or "modelConfigRules" not in config:
        return False
    rules_root = config.get("providerConfigRules")
    rules = rules_root.get("providerRules") if isinstance(rules_root, dict) else None
    if isinstance(rules, list) and any(
        isinstance(rule, dict) and rule.get("providerId") == _RETIRED_BUILTIN_PROVIDER
        for rule in rules
    ):
        return False
    return True


def _has_provider_rules(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    config = data.get("config")
    if not isinstance(config, dict):
        return False
    return isinstance(config.get("providerConfigRules"), dict)


def _choose_release(
    bundled: dict[str, Any] | None, active: dict[str, Any] | None
) -> tuple[dict[str, Any], str, int | None] | None:
    """Same revision rule as ZCode ``selectReleaseCandidate``."""
    bundled_strict = _strict_release(bundled)
    active_strict = _strict_release(active)
    if bundled_strict and active_strict:
        assert bundled is not None and active is not None
        if bundled["revision"] == active["revision"] and bundled != active:
            return bundled, "bundled", bundled["revision"]
        if active["revision"] > bundled["revision"]:
            return active, "effective", active["revision"]
        return bundled, "bundled", bundled["revision"]
    if active_strict and active is not None:
        return active, "effective", active["revision"]
    if bundled_strict and bundled is not None:
        return bundled, "bundled", bundled["revision"]
    if _has_provider_rules(bundled) and bundled is not None:
        return bundled, "bundled", None
    return None


def _load_builtin_release(
    cjs: str, app_version: str | None, settings: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Read the explicit, effective, or installed catalog. Never writes one."""
    explicit = os.environ.get(BUILTIN_PROVIDER_ENV, "").strip()
    if explicit:
        path = Path(explicit).expanduser()
        data = _read_json_optional(path)
        if not _strict_release(data) and not _has_provider_rules(data):
            raise SnowError(
                "agent_catalog_unavailable",
                f"{BUILTIN_PROVIDER_ENV} does not point at a readable ZCode catalog.",
                next_steps=(f"Point {BUILTIN_PROVIDER_ENV} at a valid zcode-builtin.json.",),
            )
        revision = data["revision"] if _strict_release(data) else None
        return data, {"source": "override", "revision": revision}
    bundled_path = _bundled_provider_file(cjs)
    bundled = _read_json_optional(bundled_path) if bundled_path is not None else None
    active_path = _active_provider_file(app_version, settings)
    active = _read_json_optional(active_path) if active_path is not None else None
    bundled_release = bundled if isinstance(bundled, dict) else None
    active_release = active if isinstance(active, dict) else None
    chosen = _choose_release(bundled_release, active_release)
    if chosen is None:
        raise SnowError(
            "agent_catalog_unavailable",
            "ZCode provider rules (zcode-builtin.json) could not be found.",
            next_steps=(
                "Install ZCode Desktop with its Resources/config/provider bundle"
                f" or set {BUILTIN_PROVIDER_ENV}.",
            ),
        )
    builtin, source, revision = chosen
    return builtin, {"source": source, "revision": revision}


def _provider_env(cjs: str, env: dict[str, str] | None = None) -> dict[str, str]:
    """Point a launch at the installed provider bundle when no catalog was resolved.

    The node bundle searches a source-tree relative path that misses Desktop's
    Resources/config directory. Explicit caller/worker environment values take
    precedence. A prepared task uses ``_catalog_launch_env`` so the native
    process receives the same resolved catalog as task preparation.
    """
    overrides = dict(env or {})
    if overrides.get(BUILTIN_PROVIDER_ENV, os.environ.get(BUILTIN_PROVIDER_ENV, "")).strip():
        return overrides
    candidate = _discover_builtin_provider_file(cjs)
    if candidate is not None:
        overrides[BUILTIN_PROVIDER_ENV] = str(candidate)
    return overrides


def _catalog_launch_env(
    cjs: str, prepared: dict[str, Any], env: dict[str, str] | None = None
) -> dict[str, str]:
    """Give the native CLI the catalog file task preparation already resolved.

    An explicit ``ZCODE_BUILTIN_PROVIDER_CONFIG_FILE`` still wins. Otherwise
    the path is the effective, bundled, or override file chosen for this
    round. A missing path falls back to the installed bundle.
    """
    overrides = dict(env or {})
    if overrides.get(BUILTIN_PROVIDER_ENV, os.environ.get(BUILTIN_PROVIDER_ENV, "")).strip():
        return overrides
    catalog_path = prepared.get("catalog_path") if isinstance(prepared, dict) else None
    if isinstance(catalog_path, str) and catalog_path.strip():
        path = Path(catalog_path)
        if not path.is_file():
            raise SnowError(
                "agent_catalog_unavailable",
                "The ZCode catalog resolved for this task is no longer readable.",
                next_steps=(
                    "Retry the task. Snow resolves the effective catalog again"
                    " and does not substitute a different model.",
                ),
            )
        overrides[BUILTIN_PROVIDER_ENV] = str(path)
        return overrides
    return _provider_env(cjs, env)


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
        " (0.17.1 and 0.18.0); upgrade acceptance has not been run for it",
    )


def _state_dir() -> Path:
    """The per-user zcode state directory (lazy: tests redirect HOME/ZCODE_DATA_BASE_DIR)."""
    base = os.environ.get("ZCODE_DATA_BASE_DIR", "").strip()
    if base:
        return Path(base).expanduser() / ".zcode" / "v2"
    return Path(STATE_DIR_RELATIVE).expanduser()


def _read_json_optional(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _extract_builtin_snapshot(builtin: dict[str, Any], family: str) -> dict[str, list[str]]:
    pcr = ((builtin.get("config") or {}).get("providerConfigRules") or {})
    template_rules = pcr.get("templateRules") if isinstance(pcr.get("templateRules"), list) else []
    provider_rules = pcr.get("providerRules") if isinstance(pcr.get("providerRules"), list) else []
    template_id = "bigmodel-api" if family == "bigmodel" else "zai-api"
    template_models: list[str] = []
    for rule in template_rules:
        if isinstance(rule, dict) and rule.get("templateId") == template_id:
            ids = (rule.get("config") or {}).get("builtinModelIds")
            if isinstance(ids, list):
                template_models = [str(item) for item in ids if item]
            break

    def rule_models(provider_id: str) -> list[str]:
        for rule in provider_rules:
            if isinstance(rule, dict) and rule.get("providerId") == provider_id:
                ids = (rule.get("config") or {}).get("builtinModelIds")
                if isinstance(ids, list):
                    return [str(item) for item in ids if item]
                return []
        return []

    return {
        "start_plan_models": rule_models(f"account:{family}-start-plan"),
        "individual_coding_plan_models": rule_models(f"account:{family}-individual-coding-plan"),
        "team_coding_plan_models": rule_models(f"account:{family}-team-coding-plan"),
        "template_models": template_models,
    }


def _fallback_catalog_snapshot(
    cjs: str, reason: str, app_version: str | None = None
) -> dict[str, Any]:
    """Read the effective or installed catalog without invoking the Desktop runtime."""
    state = _state_dir()
    settings = _read_json_optional(state / "setting.json") or {}
    builtin, builtin_catalog = _load_builtin_release(cjs, app_version, settings)
    personal = _read_json_optional(state / "provider_config.json") or {}
    family = "zai" if settings.get("providerFamilyDomain") == "zai" else "bigmodel"

    selections = settings.get("providerFamilyConnectionSelections")
    conn = selections.get(family) if isinstance(selections, dict) else None
    kind = conn.get("kind").strip() if isinstance(conn, dict) and isinstance(conn.get("kind"), str) else None
    if not kind:
        connection = {"kind": None, "connected": False, "status": "connection_missing"}
    elif kind == "individual-coding-plan":
        connection = {"kind": kind, "connected": True, "status": "connected"}
    elif kind == "team-coding-plan":
        if conn.get("organizationId") and conn.get("projectId"):
            connection = {"kind": kind, "connected": True, "status": "connected"}
        else:
            connection = {"kind": kind, "connected": False, "status": "connection_incomplete"}
    else:
        connection = {"kind": kind, "connected": False, "status": "unsupported_connection"}

    raw_default = (personal.get("config") or {}).get("defaultModelSelection")
    desktop_default = None
    if isinstance(raw_default, dict):
        opts = raw_default.get("options") if isinstance(raw_default.get("options"), dict) else {}
        desktop_default = {
            "provider_id": raw_default.get("providerId") if isinstance(raw_default.get("providerId"), str) else None,
            "model_id": raw_default.get("modelId") if isinstance(raw_default.get("modelId"), str) else None,
            "reasoning": opts.get("reasoningLevel") if isinstance(opts.get("reasoningLevel"), str) else None,
        }

    return {
        "family": family,
        "account_status": "account_unavailable",
        "connection": connection,
        "desktop_default": desktop_default,
        "builtin_catalog": builtin_catalog,
        "builtin": _extract_builtin_snapshot(builtin, family),
        "start_plan": {
            "status": "account_unavailable",
            "models": None,
            "reason": reason,
        },
    }


def _parse_runtime_error(stderr: str) -> tuple[str | None, str | None]:
    """Read controlled JSON diagnostics emitted by ``zcode_runtime.mjs``."""
    text = (stderr or "").strip()
    if not text:
        return None, None
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and isinstance(payload.get("error_code"), str):
            message = payload.get("message")
            return payload["error_code"], message if isinstance(message, str) else None
    return None, None


_SELECTION_ERROR_CODES = {
    "model_unknown": "model_unknown",
    "model_unavailable": "model_unavailable",
    "model_not_in_catalog": "model_not_in_catalog",
    "model_policy_rejected": "model_policy_rejected",
    "no_compliant_model": "no_compliant_model",
    "pinned_start_plan_unavailable": "agent_model_unavailable",
    "pinned_coding_plan_unavailable": "agent_model_unavailable",
    "account_family_changed": "agent_model_unavailable",
}


def _prepare_model(
    cjs: str, task_dir: Path, requested_model: str | None = None
) -> dict[str, Any]:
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
    error_code: str | None = None
    error_message: str | None = None
    try:
        with (resources.parent / "Info.plist").open("rb") as file:
            app_version = plistlib.load(file)["CFBundleShortVersionString"]
        command = [
            str(desktop), str(helper), str(resources), str(task_dir),
            str(task_dir / "zcode-model.json"), app_version,
        ]
        if requested_model:
            command.append(requested_model)
        result = subprocess.run(
            command,
            env={**os.environ, "ELECTRON_RUN_AS_NODE": "1"},
            capture_output=True, text=True, timeout=45,
        )
        if result.returncode != 0:
            error_code, error_message = _parse_runtime_error(result.stderr)
            raise ValueError("account runtime failed")
        data = json.loads(result.stdout)
        if not isinstance(data, dict) or not Path(data["personal"]).is_file():
            raise ValueError("invalid account runtime result")
        # The headless rounds need the Desktop bundle version for the gateway's
        # official-client headers (User-Agent / X-ZCode-App-Version).
        data["app_version"] = app_version
        return data
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as err:
        details = {"reason": error_code} if error_code else {}
        raise SnowError(
            _SELECTION_ERROR_CODES.get(error_code or "", "agent_account_unavailable"),
            error_message or "ZCode account preparation failed.",
            next_steps=(
                "Verify the ZCode Desktop login, active Start Plan or connected"
                " Coding Plan; Snow does not fall back to OpenAI or MiniMax.",
                "Inspect plan status with 'snow-agent delegate models --agent zcode'.",
            ),
            details=details,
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
            env={**os.environ, **_catalog_launch_env(cjs, prepared), "LC_ALL": "C",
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
                      f"plan={selected['plan']} "
                      f"{selected['source_provider']}/{selected['model']} "
                      f"reasoning={selected['reasoning']}; Start Plan: "
                      f"{prepared['start_status']}")
    detail = (stderr or stdout).decode("utf-8", errors="replace").strip()[-_STDERR_TAIL:]
    return False, detail or f"ping probe exited {proc.returncode} without a session"


def catalog() -> dict:
    """Read-only ZCode plan catalog: Start Plan live entitlement + Coding Plan rules.

    Reuses the effective ZCode catalog, account family/connection settings, and
    Start Plan live balance query without creating any ZCode session, writing
    task configs, sending model requests, or exposing credentials. When the
    Desktop runtime or login is unavailable, still returns the resolved catalog
    with explicit availability statuses.
    """
    cjs, reason = discover_cjs()
    if cjs is None:
        raise SnowError(
            "agent_binary_missing",
            f"Cannot read the zcode model catalog: {reason}.",
            next_steps=(
                "Install ZCode Desktop on this device or set"
                f" {CJS_OVERRIDE_ENV} to its zcode.cjs path.",
            ),
        )
    resources = Path(cjs).resolve().parent.parent
    desktop = resources.parent / "MacOS" / "ZCode"
    plist_path = resources.parent / "Info.plist"
    app_version: str | None = None
    if plist_path.is_file():
        try:
            with plist_path.open("rb") as file:
                loaded = plistlib.load(file).get("CFBundleShortVersionString")
            if isinstance(loaded, str) and loaded.strip():
                app_version = loaded.strip()
        except (OSError, ValueError, KeyError, TypeError):
            app_version = None
    snapshot: dict[str, Any] | None = None
    if desktop.is_file() and app_version:
        helper = Path(__file__).with_name("zcode_runtime.mjs")
        try:
            result = subprocess.run(
                [str(desktop), str(helper), "--catalog", str(resources), app_version],
                env={**os.environ, "ELECTRON_RUN_AS_NODE": "1"},
                capture_output=True, text=True, timeout=30,
            )
            if result.returncode == 0:
                parsed = json.loads(result.stdout)
                if isinstance(parsed, dict):
                    snapshot = parsed
        except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
            snapshot = None
    if snapshot is None:
        fallback_reason = (
            "desktop_runtime_unavailable"
            if not (desktop.is_file() and app_version)
            else "desktop_runtime_error"
        )
        snapshot = _fallback_catalog_snapshot(cjs, fallback_reason, app_version)
    return parse_zcode_catalog(snapshot)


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
    _stdout_tail: str = ""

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

    def is_credential_expired(self, exit_code: int | None) -> bool:
        """True when a non-zero exit (not signal kill) carries gateway token-expiry diagnostics."""
        if exit_code is None or exit_code <= 0:
            return False
        return is_credential_expired_error(self.stderr_tail, self._stdout_tail)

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
            joined = "\n".join(chunks)
            self._stdout_tail = joined[-_STDOUT_TAIL_BYTES:]
            self._absorb(self._parse_json(joined))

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
    def _task_model(spec: AgentStartSpec) -> str | None:
        """The optional ``--model`` for this task. Other selection fields are rejected."""
        selection = spec.selection
        if selection is None or selection.is_empty():
            return None
        if selection.provider or selection.reasoning or selection.fast or not selection.model:
            raise SnowError(
                "model_option_unsupported",
                "ZCode accepts a task-level --model only. --provider,"
                " --reasoning and --fast are not accepted.",
                next_steps=(
                    "Pass --model alone, using an id from 'snow-agent delegate"
                    " models --agent zcode'.",
                    "Omit --model to use the account plan rules.",
                ),
            )
        return selection.model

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

    def _argv(
        self,
        spec: AgentStartSpec,
        *,
        session_id: str | None = None,
        continue_latest: bool = False,
    ) -> list[str]:
        node, cjs = self._resolve()
        argv = [node, cjs, "--cwd", str(spec.cwd), "--mode", "yolo", "--json"]
        if session_id is None and not continue_latest and spec.attach is not None:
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
        elif continue_latest:
            argv += ["--continue"]
        argv += ["--prompt", spec.prompt]
        return argv

    def _spawn(self, argv: list[str], spec: AgentStartSpec) -> ZCodeProcess:
        prepared = _prepare_model(argv[1], spec.task_dir, self._task_model(spec))
        env = {**_catalog_launch_env(argv[1], prepared, spec.env),
               "ZCODE_PERSONAL_PROVIDER_CONFIG_FILE": prepared["personal"],
               **_app_version_env(prepared)}
        try:
            proc = self._spawn_prepared(argv, replace(spec, env=env))
        except Exception:
            shutil.rmtree(prepared["directory"], ignore_errors=True)
            raise
        proc.runtime_directory = prepared["directory"]
        expires_at = prepared.get("credential_expires_at")
        proc.credential_expires_at = expires_at if isinstance(expires_at, str) and expires_at else None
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
        return self._spawn(self._argv(spec), spec)

    def resume(self, session_id: str, spec: AgentStartSpec) -> ZCodeProcess:
        """Continue the session; ``--resume`` needs the full session id."""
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

    def continue_latest(self, spec: AgentStartSpec) -> ZCodeProcess:
        """Continue the latest session in ``spec.cwd`` via ``--continue``.

        Used when a mid-round failure (such as gateway credential expiry)
        ended the previous round before the end-of-turn JSON envelope could
        announce its ``sessionId``. Keeps the task's pinned model and re-resolves
        fresh credentials without re-attaching the plan snapshot.
        """
        if not (spec.task_dir / "zcode-model.json").is_file():
            raise SnowError(
                "agent_model_unknown", "This ZCode session has no recorded task model.",
                next_steps=("Check residual changes, then submit a new task"
                            " with account selection.",),
            )
        return self._spawn(self._argv(spec, continue_latest=True), spec)


Adapter = ZCodeAdapter
