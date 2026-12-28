"""Structured health diagnostics across eight offline-first domains.

``run_doctor`` renders a check tree (env / models / search / daemon /
hosts / adapters / jobs / browser). SQLite stores are opened read-only through a
``mode=ro`` URI. Native adapter probes may use their account services.
``--network`` adds Snow's own
concurrent, timeout-bounded, read-only probes: paired hosts answer one
``targets`` RPC call and each deduplicated model endpoint receives one
``GET /models``. Every check returns ``pass`` / ``warn`` / ``fail`` /
``skip`` with executable ``next_steps``; no check ever includes key
material, tokens or message content.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from . import platform_proc as pp
from .agent_adapters import adapter_registry, probe_target
from .config import ConfigStore, is_dev_runtime, resolve_config_dir
from .delegation_targets import GROK_BUILD_LABEL, GROK_BUILD_NAMES
from .errors import SnowError
from .platform_fs import is_symlink_or_junction
from .util import parse_duration, process_alive

_CATEGORIES = ("env", "models", "search", "daemon", "hosts", "adapters", "jobs", "browser")
_POOL_SIZE = 6
_STATUS_ORDER = {"pass": 0, "skip": 0, "warn": 1, "fail": 2}


def validate_only(value: str | None) -> tuple[str, ...]:
    """Parse ``--only`` into category ids; unknown ids fail structurally."""
    if value is None or not value.strip():
        return _CATEGORIES
    parts = [part.strip() for part in value.split(",") if part.strip()]
    unknown = [part for part in parts if part not in _CATEGORIES]
    if unknown or not parts:
        raise SnowError(
            "invalid_option_value",
            f"Unknown --only category: {', '.join(unknown or [value])!r}.",
            next_steps=(
                "Pick from: env, models, search, daemon, hosts, adapters, jobs, browser.",
            ),
        )
    seen: dict[str, None] = {}
    for part in parts:
        seen.setdefault(part, None)
    return tuple(seen)


def parse_probe_timeout(value: str | None) -> float:
    """The ``--timeout`` value as seconds (already validated duration)."""
    return parse_duration(value) if value is not None else 5.0


def run_doctor(
    *,
    only: str | None = None,
    network: bool = False,
    config_path: str | None = None,
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    """Run the diagnostic tree and return the structured result object."""
    selected = validate_only(only)
    started = time.monotonic()
    runners: dict[str, Callable[[], list[dict[str, Any]]]] = {
        "env": lambda: _check_env(),
        "models": lambda: _check_models(network, config_path, timeout_s),
        "search": lambda: _check_search(),
        "daemon": lambda: _check_daemon(),
        "hosts": lambda: _check_hosts(network, timeout_s),
        "adapters": lambda: _check_adapters(timeout_s),
        "jobs": lambda: _check_jobs(),
        "browser": lambda: _check_browser(timeout_s),
    }
    categories: list[dict[str, Any]] = []
    for category in selected:
        try:
            checks = runners[category]()
        except Exception as err:  # noqa: BLE001 - one broken domain never
            # hides the others; it degrades to a failing category
            checks = [
                _check(
                    f"{category}.error",
                    category,
                    "fail",
                    f"domain failed: {type(err).__name__}",
                )
            ]
        categories.append(
            {
                "id": category,
                "title": _TITLES[category],
                "status": _worst(check["status"] for check in checks),
                "checks": checks,
            }
        )
    summary = {"pass": 0, "warn": 0, "fail": 0, "skip": 0}
    for category in categories:
        for check in category["checks"]:
            summary[check["status"]] += 1
    status = _worst(
        check["status"] for category in categories for check in category["checks"]
    )
    next_steps: list[str] = []
    for category in categories:
        for check in category["checks"]:
            for step in check["next_steps"]:
                if step not in next_steps:
                    next_steps.append(step)
    return {
        "schema_version": 1,
        "ok": summary["fail"] == 0,
        "status": status,
        "mode": "network" if network else "offline",
        "duration_ms": int((time.monotonic() - started) * 1000),
        "summary": summary,
        "categories": categories,
        "next_steps": next_steps,
    }


_TITLES = {
    "env": "Runtime Environment",
    "models": "Agent Models",
    "search": "Web Search",
    "daemon": "Task Daemon & Store",
    "hosts": "Paired Hosts",
    "adapters": "Delegation Adapters",
    "jobs": "Automation Jobs",
    "browser": "Browser Automation",
}


def _check(
    check_id: str,
    label: str,
    status: str,
    summary: str,
    *,
    details: Mapping[str, Any] | None = None,
    next_steps: tuple[str, ...] = (),
) -> dict[str, Any]:
    return {
        "id": check_id,
        "label": label,
        "status": status,
        "summary": summary,
        "details": dict(details or {}),
        "next_steps": list(next_steps),
    }


def _worst(statuses) -> str:
    worst = "pass"
    for status in statuses:
        if _STATUS_ORDER.get(status, 0) > _STATUS_ORDER[worst]:
            worst = status
    return worst


# ---- env -----------------------------------------------------------------------


def _check_env() -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    version = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    if sys.version_info >= (3, 10):  # noqa: UP036 - the check is the feature
        checks.append(
            _check(
                "env.python",
                "Python runtime",
                "pass",
                f"Python {version} (>= 3.10)",
                details={"version": version},
            )
        )
    else:
        checks.append(
            _check(
                "env.python",
                "Python runtime",
                "fail",
                f"Python {version} is below the required 3.10.",
                next_steps=("Install Python 3.10 or newer and re-run snow-agent.",),
            )
        )
    git = shutil.which("git")
    if git is None:
        checks.append(
            _check(
                "env.git",
                "git",
                "fail",
                "git was not found on PATH.",
                next_steps=(
                    "Install git; delegated coding work needs it for the"
                    " controlled commit flow.",
                ),
            )
        )
    else:
        try:
            result = subprocess.run(
                [git, "--version"], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=10
            )
            summary = (result.stdout or "").strip() or f"git at {git}"
        except (OSError, subprocess.TimeoutExpired):
            summary = f"git at {git} (version check failed)"
        checks.append(_check("env.git", "git", "pass", summary, details={"path": git}))
    if pp.WINDOWS:
        shell = pp.powershell()
        if shell:
            version = ""
            try:
                version = subprocess.run(
                    [shell, "-NoProfile", "-NonInteractive", "-Command",
                     "$PSVersionTable.PSVersion.ToString()"],
                    capture_output=True, encoding="utf-8", errors="replace", timeout=10,
                ).stdout.strip()
            except (OSError, subprocess.TimeoutExpired):
                pass
            checks.append(_check("env.shell", "PowerShell", "pass",
                                 f"PowerShell {version} at {shell}", details={"path": shell}))
        else:
            checks.append(_check(
                "env.shell", "PowerShell", "fail", "PowerShell not found.",
                next_steps=("Install PowerShell 7 or enable Windows PowerShell.",),
            ))
        wt = bool(os.environ.get("WT_SESSION"))
        terminal = "Windows Terminal" if wt else "VT console required for chat"
        checks.append(_check("env.terminal", "Terminal", "pass" if wt else "skip", terminal))
    elif os.access("/bin/sh", os.X_OK):
        checks.append(_check("env.shell", "POSIX shell", "pass", "/bin/sh is executable."))
    else:
        checks.append(
            _check(
                "env.shell",
                "POSIX shell",
                "fail",
                "/bin/sh is missing or not executable.",
                next_steps=("snow-agent needs a POSIX shell for its execution entry.",),
            )
        )
    cli = shutil.which("snow-agent") or shutil.which("snow")
    if cli is not None:
        mode = "dev" if is_dev_runtime() else "release"
        checks.append(
            _check(
                "env.cli_path",
                "CLI resolution",
                "pass",
                f"{cli} ({mode} runtime)",
                details={"path": cli, "mode": mode},
            )
        )
    else:
        checks.append(
            _check(
                "env.cli_path",
                "CLI resolution",
                "warn",
                "snow-agent / snow is not on PATH.",
                next_steps=(
                    "Ensure the install directory is on PATH, or call it"
                    " via 'python -m snow_agent'.",
                ),
            )
        )
    checks.append(_check_config_dir())
    return checks


def _check_config_dir() -> dict[str, Any]:
    root = resolve_config_dir()
    if not root.is_dir():
        return _check(
            "env.config_dir",
            "Config directory",
            "warn",
            f"{root} does not exist yet.",
            details={"path": str(root)},
            next_steps=("Run 'snow-agent init' to create the configuration directory.",),
        )
    if pp.WINDOWS and is_symlink_or_junction(root):
        return _check(
            "env.config_dir", "Config directory", "fail", "Unexpected reparse point.",
            next_steps=("Use a private directory without symlinks or junctions.",),
        )
    if not os.access(root, os.W_OK):
        return _check(
            "env.config_dir",
            "Config directory",
            "fail",
            f"{root} is not writable.",
            details={"path": str(root)},
            next_steps=("Fix the directory permissions for the current user.",),
        )
    try:
        mode = f"{stat.S_IMODE(root.stat().st_mode):04o}"
    except OSError:
        mode = None
    if not pp.WINDOWS and mode is not None and mode != "0700":
        return _check(
            "env.config_dir",
            "Config directory",
            "warn",
            f"{root} has mode {mode}; owner-only 0700 is recommended.",
            details={"path": str(root), "mode": mode},
            next_steps=(f"chmod 700 {root}",),
        )
    return _check(
        "env.config_dir",
        "Config directory",
        "pass",
        f"{root} is writable." if pp.WINDOWS else f"{root} exists, is writable and owner-only.",
        details={"path": str(root), "mode": mode or ""},
    )


# ---- models ----------------------------------------------------------------------


def _check_models(network: bool, config_path: str | None, timeout_s: float) -> list[dict[str, Any]]:
    from .agent_models import load_models_config
    from .provider_catalog import CATALOG_TTL_SECONDS

    checks: list[dict[str, Any]] = []
    root = resolve_config_dir()
    models_path = Path(config_path) if config_path else root / "models.yaml"
    if not models_path.is_file():
        checks.append(
            _check(
                "models.config",
                "models.yaml",
                "warn",
                f"No model configuration at {models_path}.",
                details={"config_path": str(models_path)},
                next_steps=(
                    "Run 'snow-agent agent providers' and 'snow-agent agent setup'"
                    " to configure a provider.",
                ),
            )
        )
        checks.append(
            _check("models.credentials", "Model credentials", "skip", "No models configured.")
        )
        checks.append(_check_catalog_cache(root, "provider-catalog.json", CATALOG_TTL_SECONDS))
        if network:
            checks.append(
                _check(
                    "models.endpoint",
                    "Model endpoints",
                    "skip",
                    "No models configured; nothing to probe.",
                )
            )
        return checks
    try:
        config = load_models_config(config_path)
        config_status = None
    except SnowError as err:
        config_status = err
    if config_status is not None:
        status = "fail"
        checks.append(
            _check(
                "models.config",
                "models.yaml",
                status,
                f"{models_path} could not be parsed: {config_status.message}",
                details={"config_path": str(models_path), "code": config_status.code},
                next_steps=config_status.next_steps,
            )
        )
        checks.append(
            _check("models.credentials", "Model credentials", "skip", "models.yaml is broken.")
        )
        checks.append(_check_catalog_cache(root, "provider-catalog.json", CATALOG_TTL_SECONDS))
        return checks
    try:
        mode = f"{stat.S_IMODE(models_path.stat().st_mode):04o}"
    except OSError:
        mode = None
    summary = f"{len(config.entries)} model(s) configured"
    steps: tuple[str, ...] = ()
    if pp.WINDOWS and is_symlink_or_junction(models_path):
        status = "fail"
        summary += " (unexpected reparse point)"
        steps = ("Use a regular models.yaml file.",)
    elif not pp.WINDOWS and mode is not None and mode != "0600":
        status = "warn"
        steps = (f"chmod 600 {models_path}",)
        summary += f"; mode {mode} is wider than the recommended 0600"
    else:
        status = "pass"
    checks.append(
        _check(
            "models.config",
            "models.yaml",
            status,
            summary,
            details={"config_path": str(models_path), "mode": mode or ""},
            next_steps=steps,
        )
    )
    missing: list[str] = []
    for entry in config.entries:
        if entry.api_key is None and not entry.api_key_path.is_file():
            missing.append(entry.id)
    if missing:
        checks.append(
            _check(
                "models.credentials",
                "Model credentials",
                "fail",
                f"Missing key material for: {', '.join(missing)}.",
                details={"missing": missing},
                next_steps=(
                    "Re-run 'snow-agent agent setup --provider <id> --api-key-stdin'"
                    " for the named model(s).",
                ),
            )
        )
    else:
        checks.append(
            _check(
                "models.credentials",
                "Model credentials",
                "pass",
                f"Key material present for all {len(config.entries)} model(s).",
            )
        )
    checks.append(_check_catalog_cache(root, "provider-catalog.json", CATALOG_TTL_SECONDS))
    checks.extend(_check_model_endpoints(network, config, timeout_s))
    return checks


def _check_catalog_cache(root: Path, filename: str, ttl_seconds: float) -> dict[str, Any]:
    path = root / filename
    if not path.is_file():
        return _check(
            "models.catalog_cache",
            "Model catalog cache",
            "warn",
            f"No local catalog cache at {path}.",
            next_steps=("Run 'snow-agent agent providers' once to refresh the catalog cache.",),
        )
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        fetched_at = float(payload.get("fetched_at"))
    except (OSError, ValueError, TypeError, AttributeError):
        return _check(
            "models.catalog_cache",
            "Model catalog cache",
            "warn",
            f"{path} is not a valid cache file.",
            next_steps=("Remove the file and run 'snow-agent agent providers' to rebuild it.",),
        )
    age = time.time() - fetched_at
    if age > ttl_seconds:
        return _check(
            "models.catalog_cache",
            "Model catalog cache",
            "warn",
            f"The catalog cache is {int(age / 86400)} day(s) old.",
            next_steps=("Run 'snow-agent agent providers --refresh' to update it.",),
        )
    return _check(
        "models.catalog_cache",
        "Model catalog cache",
        "pass",
        f"Catalog cache present ({int(age / 3600)}h old).",
    )


def _check_model_endpoints(network: bool, config: Any, timeout_s: float) -> list[dict[str, Any]]:
    """One read-only /models probe per deduplicated endpoint (network mode)."""
    if not network:
        return [
            _check(
                "models.endpoint",
                "Model endpoints",
                "skip",
                "Offline mode: pass --network to probe the configured endpoints.",
            )
        ]
    endpoints: dict[tuple[str, str, str], str] = {}
    for entry in config.entries:
        key = (entry.provider, entry.protocol, entry.base_url)
        endpoints.setdefault(key, entry.id)
    if not endpoints:
        return []
    from .agent_models import read_api_key

    with concurrent.futures.ThreadPoolExecutor(max_workers=_POOL_SIZE) as pool:
        futures = {}
        for (provider, protocol, base_url), _representative in endpoints.items():
            entry = next(
                item
                for item in config.entries
                if item.protocol == protocol and item.base_url == base_url
            )
            futures[
                pool.submit(
                    _probe_endpoint, protocol, base_url, read_api_key(entry), timeout_s
                )
            ] = (provider, protocol, base_url)
        out: list[dict[str, Any]] = []
        for future, key in futures.items():
            provider, protocol, base_url = key
            check_id = f"models.endpoint.{provider}"
            try:
                verdict = future.result()
            except SnowError as err:
                out.append(_endpoint_check(check_id, provider, base_url, err))
                continue
            except Exception as err:  # noqa: BLE001 - probe failures are findings
                out.append(
                    _check(
                        check_id,
                        f"Endpoint {provider}",
                        "fail",
                        f"{base_url}: {type(err).__name__}",
                        details={"base_url": base_url},
                    )
                )
                continue
            out.append(
                _check(
                    check_id,
                    f"Endpoint {provider}",
                    "pass",
                    f"{base_url} listed {verdict} model(s).",
                    details={"base_url": base_url, "models": verdict},
                )
            )
        return out


def _probe_endpoint(protocol: str, base_url: str, api_key: str, timeout_s: float) -> int:
    """One read-only ``/models`` probe, bounded by ``timeout_s``; count."""
    import asyncio

    from .provider_models import list_endpoint_models

    async def bounded() -> int:
        return await asyncio.wait_for(
            list_endpoint_models(protocol=protocol, base_url=base_url, api_key=api_key),
            timeout=timeout_s,
        )

    try:
        return len(asyncio.run(bounded()))
    except asyncio.TimeoutError as err:
        raise SnowError(
            "model_request_failed",
            f"{base_url} did not answer within {timeout_s:g}s.",
            next_steps=("Retry with a larger --timeout, or check reachability.",),
        ) from err


def _endpoint_check(check_id: str, provider: str, base_url: str, err: SnowError) -> dict[str, Any]:
    if err.code == "model_list_unavailable":
        return _check(
            check_id,
            f"Endpoint {provider}",
            "warn",
            f"{base_url} exposes no /models listing route.",
            details={"base_url": base_url, "code": err.code},
            next_steps=err.next_steps,
        )
    return _check(
        check_id,
        f"Endpoint {provider}",
        "fail",
        f"{base_url}: {err.code} - {err.message}",
        details={"base_url": base_url, "code": err.code},
        next_steps=err.next_steps,
    )


# ---- search ------------------------------------------------------------------------


def _check_search() -> list[dict[str, Any]]:
    from .search_config import load_search_config

    checks: list[dict[str, Any]] = []
    try:
        config = load_search_config()
        broken: SnowError | None = None
    except SnowError as err:
        config = None
        broken = err
    if broken is not None:
        return [
            _check(
                "search.config",
                "search.yaml",
                "fail",
                broken.message,
                details={"code": broken.code},
                next_steps=broken.next_steps,
            ),
            _check("search.credentials", "Search credentials", "skip", "search.yaml is broken."),
        ]
    if not config.entries and not config.unknown_ids:
        missing_note = (
            "No search provider configured."
            if not config.config_path.is_file()
            else "search.yaml exists but configures no connected provider."
        )
        return [
            _check(
                "search.config",
                "search.yaml",
                "warn",
                missing_note,
                next_steps=(
                    "Configure one with 'snow-agent agent search add <provider>';"
                    " WebSearch stays unavailable until then.",
                ),
            ),
            _check("search.credentials", "Search credentials", "skip", "No provider configured."),
        ]
    steps: tuple[str, ...] = ()
    status = "pass"
    summary = f"{len(config.entries)} provider(s) configured"
    if config.unknown_ids:
        status = "warn"
        summary += f"; unknown ids: {', '.join(config.unknown_ids)}"
        steps = tuple(
            f"snow-agent agent search remove {provider_id}"
            for provider_id in config.unknown_ids
        )
    checks.append(
        _check(
            "search.config",
            "search.yaml",
            status,
            summary,
            details={"config_path": str(config.config_path)},
            next_steps=steps,
        )
    )
    missing_keys = [
        entry.id
        for entry in config.entries
        if entry.api_key is None and not entry.api_key_path.is_file()
    ]
    if missing_keys:
        checks.append(
            _check(
                "search.credentials",
                "Search credentials",
                "fail",
                f"Missing key material for: {', '.join(missing_keys)}.",
                details={"missing": missing_keys},
                next_steps=("Re-run 'snow-agent agent search add <provider>'.",),
            )
        )
    else:
        checks.append(
            _check(
                "search.credentials",
                "Search credentials",
                "pass",
                f"Key material present for all {len(config.entries)} provider(s).",
            )
        )
    return checks


# ---- daemon ------------------------------------------------------------------------


def _daemon_running() -> tuple[bool, int | None, int | None]:
    """Liveness from the pid file alone: (running, pid, listen_port)."""
    root = resolve_config_dir()
    pid_path = root / "daemon.pid"
    if not pid_path.exists():
        return False, None, None
    try:
        payload = json.loads(pid_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False, None, None
    if not isinstance(payload, dict):
        return False, None, None
    pid = payload.get("pid")
    if isinstance(pid, int) and process_alive(pid, payload.get("started_at")):
        port = payload.get("listen_port")
        return True, pid, port if isinstance(port, int) else None
    return False, None, None


def _check_daemon() -> list[dict[str, Any]]:
    from .task_schema import SCHEMA_VERSION

    checks: list[dict[str, Any]] = []
    running, pid, port = _daemon_running()
    if running:
        port_text = f", listening on port {port}" if port is not None else ""
        checks.append(
            _check(
                "daemon.process",
                "Task daemon",
                "pass",
                f"Running (pid {pid}{port_text}).",
                details={"pid": pid, "port": port},
            )
        )
    else:
        stale = (resolve_config_dir() / "daemon.pid").exists()
        checks.append(
            _check(
                "daemon.process",
                "Task daemon",
                "warn",
                "Not running."
                + (" A stale daemon.pid file was found." if stale else ""),
                details={"stale_pid_file": stale},
                next_steps=(
                    "Start it with 'snow-agent daemon start' (add --port for LAN pairing).",
                ),
            )
        )
    checks.append(_check_task_store(resolve_config_dir(), SCHEMA_VERSION))
    return checks


def _check_task_store(root: Path, schema_version: int) -> dict[str, Any]:
    db_path = root / "tasks.sqlite3"
    if not db_path.is_file():
        return _check(
            "daemon.task_store",
            "Task store",
            "pass",
            "No task store yet (the daemon has never run here).",
            details={"db_path": str(db_path)},
        )
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT value FROM meta WHERE key='schema_version'"
            ).fetchone()
            version = int(row["value"]) if row else 0
            if version > schema_version:
                return _check(
                    "daemon.task_store",
                    "Task store",
                    "fail",
                    f"Task store schema version {version} is newer than this build"
                    f" (supports up to {schema_version}).",
                    details={"db_path": str(db_path), "schema_version": version},
                    next_steps=("Upgrade snow-agent on this device.",),
                )
            counts = {
                row["state"]: row["n"]
                for row in conn.execute(
                    "SELECT state, COUNT(*) AS n FROM tasks WHERE state IN"
                    " ('failed','blocked','unknown') GROUP BY state"
                )
            }
        finally:
            conn.close()
    except (sqlite3.Error, ValueError, TypeError) as err:
        return _check(
            "daemon.task_store",
            "Task store",
            "fail",
            f"{db_path} could not be read: {type(err).__name__}",
            details={"db_path": str(db_path)},
            next_steps=("Inspect the file; a backup before repair is advisable.",),
        )
    stuck = sum(counts.values())
    if stuck:
        return _check(
            "daemon.task_store",
            "Task store",
            "warn",
            f"Schema {version}; {stuck} task(s) failed/blocked/unknown awaiting attention.",
            details={"db_path": str(db_path), "schema_version": version, "states": counts},
            next_steps=("Review them with 'snow-agent task list --type failed --json'.",),
        )
    return _check(
        "daemon.task_store",
        "Task store",
        "pass",
        f"Schema {version}, no failed/blocked/unknown tasks.",
        details={"db_path": str(db_path), "schema_version": version},
    )


# ---- hosts ------------------------------------------------------------------------


def _check_hosts(network: bool, timeout_s: float) -> list[dict[str, Any]]:
    store = ConfigStore()
    checks: list[dict[str, Any]] = []
    config_file = store.config_path
    hosts: list[Any] = []
    if config_file.exists():
        try:
            hosts = list(store._parse(config_file.read_bytes()).hosts)
        except SnowError as err:
            return [
                _check(
                    "hosts.config",
                    "Host configuration",
                    "fail",
                    err.message,
                    details={"code": err.code},
                    next_steps=err.next_steps,
                )
            ]
    legacy = [host.name for host in hosts if host.transport == "ssh"]
    summary = f"{len(hosts)} host(s) registered"
    status = "pass"
    steps: tuple[str, ...] = ()
    if legacy:
        status = "warn"
        summary += f"; legacy SSH record(s): {', '.join(legacy)}"
        steps = tuple(
            f"snow-agent host pair http://<target-ip>:<port> {name}" for name in legacy
        )
    checks.append(
        _check(
            "hosts.config",
            "Host configuration",
            status,
            summary,
            details={"count": len(hosts), "legacy_ssh": legacy},
            next_steps=steps,
        )
    )
    http_hosts = [host for host in hosts if host.transport == "http"]
    if not http_hosts:
        checks.append(
            _check(
                "hosts.connectivity",
                "Paired host connectivity",
                "skip",
                "No paired HTTP host registered.",
            )
        )
        return checks
    if not network:
        checks.append(
            _check(
                "hosts.connectivity",
                "Paired host connectivity",
                "skip",
                "Offline mode: pass --network to probe the paired hosts.",
            )
        )
        return checks
    from .task_transport import remote_call

    with concurrent.futures.ThreadPoolExecutor(max_workers=_POOL_SIZE) as pool:
        futures = {
            pool.submit(_probe_host, remote_call, host.name, timeout_s): host.name
            for host in http_hosts
        }
        for future, name in futures.items():
            check_id = f"hosts.connectivity.{name}"
            try:
                targets = future.result()
            except SnowError as err:
                checks.append(
                    _check(
                        check_id,
                        f"Host {name}",
                        "fail",
                        f"{err.code} - {err.message}",
                        next_steps=err.next_steps
                        or (
                            f"Verify the host address with 'snow-agent host show {name}'.",
                            "Re-pair with 'snow-agent host pair <address> <name>'"
                            " if the credential was rejected.",
                        ),
                    )
                )
                continue
            except Exception as err:  # noqa: BLE001 - probe failures are findings
                checks.append(
                    _check(
                        check_id,
                        f"Host {name}",
                        "fail",
                        f"probe failed: {type(err).__name__}",
                    )
                )
                continue
            checks.append(
                _check(
                    check_id,
                    f"Host {name}",
                    "pass",
                    f"RPC reachable; {targets} delegation target(s).",
                    details={"targets": targets},
                )
            )
    return checks


def _probe_host(remote_call: Callable[..., Any], name: str, timeout_s: float) -> int:
    """One ``targets`` RPC call; returns the target count.

    The worker thread's outcome (value or exception) is handed back through
    the result cell so a failing RPC surfaces as the check's verdict instead
    of silently reading as zero targets.
    """
    import threading

    result: dict[str, Any] = {}
    failures: list[BaseException] = []

    def run() -> None:
        try:
            result["payload"] = remote_call(name, "targets", {})
        except BaseException as exc:  # noqa: BLE001 - relayed to the caller
            failures.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(timeout_s)
    if thread.is_alive():
        raise SnowError(
            "rpc_timeout",
            f"Host {name} did not answer within {timeout_s:g}s.",
            next_steps=("Check that the device is reachable and its daemon runs with --port.",),
        )
    if failures:
        raise failures[0]
    payload = result.get("payload") or {}
    targets = payload.get("targets") or payload.get("agents") or []
    return len(targets) if isinstance(targets, list) else 0


# ---- adapters ---------------------------------------------------------------------


def _check_adapters(timeout_s: float) -> list[dict[str, Any]]:
    """Adapter availability probes, concurrent and timeout-bounded."""
    registry = adapter_registry()

    def probe(agent: str) -> dict[str, Any]:
        product = GROK_BUILD_LABEL if agent in GROK_BUILD_NAMES else f"{agent} CLI"
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(probe_target, agent)
            try:
                result = future.result(timeout=timeout_s)
            except concurrent.futures.TimeoutError as err:
                raise SnowError(
                    "adapter_probe_timeout",
                    f"The {product} probe exceeded {timeout_s:g}s.",
                    next_steps=(f"Check the {product} installation on this device.",),
                ) from err
            return result.to_dict()

    with concurrent.futures.ThreadPoolExecutor(max_workers=_POOL_SIZE) as pool:
        futures = {}
        for agent, module in sorted(registry.items()):
            if module not in futures:
                futures[module] = pool.submit(probe, agent)
        checks: list[dict[str, Any]] = []
        for agent, module in sorted(registry.items()):
            future = futures[module]
            check_id = f"adapters.{agent}"
            product = GROK_BUILD_LABEL if agent in GROK_BUILD_NAMES else f"{agent} CLI"
            try:
                payload = future.result()
            except SnowError as err:
                checks.append(
                    _check(
                        check_id,
                        f"Adapter {agent}",
                        "warn",
                        err.message,
                        next_steps=err.next_steps,
                    )
                )
                continue
            except Exception as err:  # noqa: BLE001 - probe failures are findings
                checks.append(
                    _check(
                        check_id,
                        f"Adapter {agent}",
                        "warn",
                        f"probe failed: {type(err).__name__}",
                    )
                )
                continue
            if payload.get("available"):
                checks.append(
                    _check(
                        check_id,
                        f"Adapter {agent}",
                        "pass",
                        f"{product} available on this device.",
                    )
                )
            else:
                reason = payload.get("unavailable_reason") or "not detected"
                checks.append(
                    _check(
                        check_id,
                        f"Adapter {agent}",
                        "warn",
                        f"{agent}: {reason}",
                        next_steps=(
                            f"Check the {product} installation and credentials;"
                            " other targets stay usable.",
                        ),
                    )
                )
    unavailable = sum(1 for check in checks if check["status"] == "warn")
    if checks and unavailable == len(checks):
        checks.append(
            _check(
                "adapters.summary",
                "Delegation targets",
                "warn",
                "No delegation target is available on this device.",
                next_steps=(
                    "Configure Snow with agent setup or install a supported coding agent CLI"
                    " (Codex, OpenCode, Claude Code, Antigravity, ZCode or Grok Build).",
                ),
            )
        )
    return checks


# ---- jobs ------------------------------------------------------------------------


def _check_jobs() -> list[dict[str, Any]]:
    root = resolve_config_dir()
    db_path = root / "jobs.sqlite3"
    if not db_path.is_file():
        return [
            _check(
                "jobs.store",
                "Job store",
                "pass",
                "No job store yet ('job add' creates it on first use).",
                details={"db_path": str(db_path)},
            )
        ]
    try:
        from .job_store import job_store_diagnostics

        overview = job_store_diagnostics(
            db_path, daemon_running=_daemon_running()[0]
        )
    except ImportError:
        return [
            _check(
                "jobs.store",
                "Job store",
                "warn",
                f"{db_path} exists but this build cannot read it.",
                next_steps=("Upgrade snow-agent to manage jobs on this device.",),
            )
        ]
    except (SnowError, sqlite3.Error) as err:
        code = err.code if isinstance(err, SnowError) else "sqlite_error"
        return [
            _check(
                "jobs.store",
                "Job store",
                "fail",
                f"{db_path} could not be read ({code}).",
                details={"db_path": str(db_path)},
            )
        ]
    checks: list[dict[str, Any]] = []
    status = "pass"
    summary = f"{overview['total']} job(s), {overview['enabled']} enabled"
    steps: tuple[str, ...] = ()
    if overview["total"] and overview["enabled"] and not overview["daemon_running"]:
        status = "warn"
        summary += "; enabled jobs exist but the daemon is not running"
        steps = ("snow-agent daemon start",)
    if overview["recent_failures"]:
        status = "warn" if status == "pass" else status
        summary += f"; {overview['recent_failures']} recent failed run(s)"
        names = ", ".join(overview["failed_jobs"])
        steps = steps + (f"snow-agent job history {names}" if names else (),)
    checks.append(
        _check(
            "jobs.store",
            "Job store",
            status,
            summary,
            details={"db_path": str(db_path), **overview},
            next_steps=steps,
        )
    )
    return checks


# ---- browser ----------------------------------------------------------------------


def _check_browser(timeout_s: float) -> list[dict[str, Any]]:
    from .browser_runtime import (
        MIN_NODE_MAJOR,
        detect_node,
        detect_playwright_cli,
        detect_system_browsers,
    )
    from .browser_sessions import probe_attachable_browsers

    checks: list[dict[str, Any]] = []
    node = detect_node()
    if node.meets_requirement:
        checks.append(
            _check(
                "browser.node",
                "Node.js runtime",
                "pass",
                f"Node {node.version} ({node.source}) at {node.path}.",
                details={"source": node.source, "version": node.version, "path": node.path},
            )
        )
    elif node.source == "system":
        checks.append(
            _check(
                "browser.node",
                "Node.js runtime",
                "warn",
                f"System Node {node.version or 'unknown'} is below the required"
                f" >= {MIN_NODE_MAJOR}.",
                details={"source": node.source, "version": node.version, "path": node.path},
                next_steps=(
                    "Run 'snow browser setup' to install a managed Node.js LTS runtime.",
                ),
            )
        )
    else:
        checks.append(
            _check(
                "browser.node",
                "Node.js runtime",
                "warn",
                f"No Node.js >= {MIN_NODE_MAJOR} runtime found.",
                details={"source": "missing"},
                next_steps=(
                    "Run 'snow browser setup' to install managed Node LTS and @playwright/cli.",
                ),
            )
        )

    cli = detect_playwright_cli(node=node if node.meets_requirement else None)
    if cli.source != "missing":
        ver = f" {cli.version}" if cli.version else ""
        checks.append(
            _check(
                "browser.cli",
                "@playwright/cli",
                "pass",
                f"playwright-cli{ver} ({cli.source}) at {cli.path}.",
                details={"source": cli.source, "version": cli.version, "path": cli.path},
            )
        )
    else:
        checks.append(
            _check(
                "browser.cli",
                "@playwright/cli",
                "warn",
                "@playwright/cli is not installed yet.",
                details={"source": "missing"},
                next_steps=(
                    "Run 'snow browser setup' (or run any 'snow browser run' command"
                    " to bootstrap automatically).",
                ),
            )
        )

    browsers = detect_system_browsers()
    if browsers:
        names = ", ".join(b.name for b in browsers)
        checks.append(
            _check(
                "browser.chrome",
                "System Chrome/Edge",
                "pass",
                f"Detected system browser(s): {names}.",
                details={"browsers": [b.to_dict() for b in browsers]},
            )
        )
    else:
        checks.append(
            _check(
                "browser.chrome",
                "System Chrome/Edge",
                "warn",
                "No system Chrome or Microsoft Edge installation detected.",
                details={"browsers": []},
                next_steps=(
                    "Install Google Chrome or run 'snow browser setup --install-browser'"
                    " to download Playwright Chromium.",
                ),
            )
        )

    if cli.source == "missing":
        checks.append(
            _check(
                "browser.attach",
                "Real browser attach",
                "skip",
                "@playwright/cli is not installed; skipping live attach probe.",
            )
        )
        return checks

    probe = probe_attachable_browsers(
        cli,
        node=node if node.meets_requirement else None,
        timeout_s=min(timeout_s, 5.0),
    )
    attachable = probe.get("attachable") or []
    active = any(item.get("attached") for item in probe.get("active_sessions", []))
    if probe.get("probed") and (attachable or active):
        targets = ", ".join(f"{t['channel']} ({t['mode']})" for t in attachable)
        checks.append(
            _check(
                "browser.attach",
                "Real browser attach",
                "pass",
                f"{len(attachable)} attachable browser target(s) ready: {targets}."
                if attachable else "An attached browser session is active.",
                details={"attachable": attachable},
            )
        )
    elif probe.get("probed"):
        checks.append(
            _check(
                "browser.attach",
                "Real browser attach",
                "warn",
                "No real browser connection is ready.",
                next_steps=("Run 'snow browser connect' to request browser authorization.",),
                details={"needs_enable": probe.get("needs_enable") or []},
            )
        )
    else:
        checks.append(
            _check(
                "browser.attach",
                "Real browser attach",
                "warn",
                f"Live attach probe did not complete: {probe.get('error') or 'unknown error'}.",
                next_steps=("Run 'snow browser status' to inspect browser availability.",),
            )
        )
    return checks
