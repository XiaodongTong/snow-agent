"""Read-only configuration inspection for ``config path`` / ``config show``.

Zero side effects: this module never calls :meth:`ConfigStore.load` (it
creates the directory layout), never touches a mutator, and never opens a
SQLite database for writing. Files are parsed directly; a broken file
degrades its own section to ``status="invalid"`` with sanitized recovery
steps while every other section still renders. No key material, pairing
token, token hash or custom header value ever appears in the output —
custom headers are reported by name only, and URL-like environment values
have ``user:password@`` userinfo stripped.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .config import CONFIG_FILENAME, SCHEMA_VERSION, ConfigStore, is_dev_runtime, resolve_config_dir
from .errors import SnowError
from .util import process_alive

ENV_KEYS = (
    "SNOW_AGENT_CONFIG_DIR",
    "SNOW_AGENT_LOG_LEVEL",
    "SNOW_AGENT_CATALOG_URL",
    "SNOW_DAEMON_TICK_S",
)

ENV_DEFAULTS = {
    "SNOW_AGENT_LOG_LEVEL": "ERROR",
    "SNOW_AGENT_CATALOG_URL": "https://models.dev/api.json",
    "SNOW_DAEMON_TICK_S": "1.0",
}

_SECTIONS = (
    "all",
    "paths",
    "env",
    "hosts",
    "commands",
    "models",
    "search",
    "jobs",
    "daemon",
)


def validate_section(value: str) -> str:
    """Accept a ``--section`` value; unknown values fail structurally."""
    if value not in _SECTIONS:
        raise SnowError(
            "invalid_option_value",
            f"Unknown --section value {value!r}; expected one of:"
            f" {', '.join(_SECTIONS)}.",
            next_steps=("Run 'snow-agent config show --help' for the section list.",),
        )
    return value


def _sanitize_url(value: str) -> str:
    """Strip ``user:password@`` userinfo from a URL-shaped string."""
    try:
        parts = urlsplit(value)
    except ValueError:
        return value
    if parts.username is None and parts.password is None:
        return value
    host = parts.netloc.rsplit("@", 1)[-1]
    return urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))


def _mode_of(path: Path) -> str | None:
    """The octal permission digits of ``path`` (``None`` when absent)."""
    try:
        return f"{stat.S_IMODE(path.stat().st_mode):04o}"
    except OSError:
        return None


def _entry(path: Path, *, kind_hint: str | None = None) -> dict[str, Any]:
    is_dir = path.is_dir()
    exists = is_dir or path.is_file()
    kind = "dir" if is_dir else (kind_hint or "file")
    info: dict[str, Any] = {
        "path": str(path),
        "kind": kind,
        "exists": exists,
        "mode": _mode_of(path) if exists else None,
        "size_bytes": path.stat().st_size if exists and not is_dir else None,
    }
    return info


def inspect_paths(base_dir: Path | None = None) -> dict[str, Any]:
    """Every core configuration / runtime path with existence metadata."""
    root = resolve_config_dir(base_dir)
    from .provider_catalog import CATALOG_FILENAME
    from .task_store import LOGS_DIRNAME, TASKS_DIRNAME

    paths = {
        "config_dir": _entry(root, kind_hint="dir"),
        "config_file": _entry(root / CONFIG_FILENAME),
        "pairings_file": _entry(root / "pairings.json"),
        "models_file": _entry(root / "models.yaml"),
        "rules_file": _entry(root / "rules.yaml"),
        "search_file": _entry(root / "search.yaml"),
        "tasks_db": _entry(root / "tasks.sqlite3"),
        "agent_sessions_db": _entry(root / "agent_sessions.sqlite3"),
        "sessions_dir": _entry(root / "sessions", kind_hint="dir"),
        "jobs_db": _entry(root / "jobs.sqlite3"),
        "catalog_cache": _entry(root / CATALOG_FILENAME),
        "daemon_pid": _entry(root / "daemon.pid"),
        "logs_dir": _entry(root / LOGS_DIRNAME),
        "tasks_dir": _entry(root / TASKS_DIRNAME),
    }
    return {
        "config_dir": str(root),
        "config_dir_source": _config_dir_source(),
        "dev_runtime": is_dev_runtime(),
        "paths": paths,
    }


def _config_dir_source() -> str:
    if os.environ.get("SNOW_AGENT_CONFIG_DIR"):
        return "env:SNOW_AGENT_CONFIG_DIR"
    return "default_dev" if is_dev_runtime() else "default_release"


def _env_section() -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for key in ENV_KEYS:
        raw = os.environ.get(key)
        if raw is not None:
            value = _sanitize_url(raw) if "://" in raw else raw
            out[key] = {"set": True, "value": value}
        else:
            out[key] = {"set": False, "value": ENV_DEFAULTS.get(key)}
    return out


def _subsection(section: str, requested: str) -> bool:
    return requested in ("all", section)


def inspect_config(
    section: str = "all", models_config_path: str | None = None
) -> dict[str, Any]:
    """The full read-only view; per-section failures stay inside the section."""
    validate_section(section)
    out: dict[str, Any] = {
        "schema_version": 1,
        "ok": True,
        "section": section,
        "runtime": {
            "version": _runtime_version(),
            "dev_runtime": is_dev_runtime(),
            "config_dir": str(resolve_config_dir()),
            "config_dir_source": _config_dir_source(),
        },
    }
    if _subsection("env", section):
        out["env"] = _env_section()
    if _subsection("paths", section):
        out["paths"] = inspect_paths()["paths"]
    if _subsection("hosts", section):
        out["effective"] = out.get("effective") or {}
        out["effective"]["hosts"] = _hosts_section()
    if _subsection("commands", section):
        out["effective"] = out.get("effective") or {}
        out["effective"]["commands"] = _commands_section()
    if _subsection("models", section):
        out["effective"] = out.get("effective") or {}
        out["effective"]["models"] = _models_section(models_config_path)
    if _subsection("search", section):
        out["effective"] = out.get("effective") or {}
        out["effective"]["search"] = _search_section()
    if _subsection("jobs", section):
        out["effective"] = out.get("effective") or {}
        out["effective"]["jobs"] = _jobs_section()
    if _subsection("daemon", section):
        out["effective"] = out.get("effective") or {}
        out["effective"]["daemon"] = _daemon_section()
    return out


def _runtime_version() -> str:
    from .. import __version__

    return __version__


def _hosts_section() -> dict[str, Any]:
    store = ConfigStore()
    section: dict[str, Any] = {"status": "ok", "schema_version": SCHEMA_VERSION}
    config_path = store.config_path
    if not config_path.exists():
        section["status"] = "missing"
        section["count"] = 0
        section["legacy_ssh_count"] = 0
        section["items"] = []
        section["pairings"] = []
        return section
    try:
        data = store._parse(config_path.read_bytes())
    except SnowError as err:
        section["status"] = "invalid"
        section["error"] = err.to_dict()
        return section
    items = []
    legacy = 0
    for host in data.hosts:
        if host.transport == "ssh":
            legacy += 1
        items.append(
            {
                "name": host.name,
                "transport": host.transport,
                "address": host.address,
                "credential_configured": bool(host.token),
            }
        )
    section.update(
        {
            "schema_version": data.schema_version,
            "count": len(items),
            "legacy_ssh_count": legacy,
            "items": items,
            "pairings": _pairings_section(),
        }
    )
    return section


def _pairings_section() -> list[dict[str, Any]]:
    """The callee-side pairings (public fields only, no token hashes)."""
    from .pairing import PairingStore

    store = PairingStore()
    path = store.pairings_path
    if not path.exists():
        return []
    try:
        return store.list_pairings()
    except SnowError:
        return []  # the hosts section already carries the corrupt-file error


def _commands_section() -> dict[str, Any]:
    store = ConfigStore()
    section: dict[str, Any] = {"status": "ok"}
    config_path = store.config_path
    if not config_path.exists():
        section["status"] = "missing"
        section["count"] = 0
        section["items"] = []
        return section
    try:
        data = store._parse(config_path.read_bytes())
    except SnowError as err:
        section["status"] = "invalid"
        section["error"] = err.to_dict()
        return section
    section["count"] = len(data.commands)
    section["items"] = [
        {"name": cmd.name, "host": cmd.host, "bin": cmd.bin, "cwd": cmd.cwd}
        for cmd in data.commands
    ]
    return section


def _models_section(models_config_path: str | None) -> dict[str, Any]:
    from .agent_models import load_models_config

    path = Path(models_config_path) if models_config_path else None
    try:
        config = load_models_config(path)
    except SnowError as err:
        status = "missing" if err.code == "model_config_missing" else "invalid"
        return {
            "status": status,
            "config_path": str(path or _default_models_path()),
            "error": err.to_dict(),
        }
    providers: dict[str, dict[str, Any]] = {}
    for entry in config.entries:
        record = providers.setdefault(
            entry.provider,
            {
                "id": entry.provider,
                "name": entry.display_provider,
                "protocol": entry.protocol,
                "base_url": entry.base_url,
                "key_source": "inline" if entry.api_key is not None else "file",
                "key_configured": (
                    True
                    if entry.api_key is not None
                    else entry.api_key_path.is_file()
                ),
                "model_count": 0,
                "header_names": sorted(entry.headers or {}),
            },
        )
        record["model_count"] += 1
    return {
        "status": "ok",
        "config_path": str(config.config_path),
        "default_model": config.default_id,
        "model_count": len(config.entries),
        "providers": list(providers.values()),
    }


def _default_models_path() -> Path:
    return ConfigStore().base_dir / "models.yaml"


def _search_section() -> dict[str, Any]:
    from .search_config import describe_search_providers, load_search_config

    try:
        config = load_search_config()
    except SnowError as err:
        return {
            "status": "invalid",
            "config_path": str(getattr(err, "details", {}).get("config_path", "")),
            "error": err.to_dict(),
        }
    exists = config.config_path.is_file()
    default = config.default_id or (
        config.entries[0].id if config.entries else None
    )
    return {
        "status": "ok" if exists else "missing",
        "config_path": str(config.config_path),
        "default_provider": default,
        "providers": describe_search_providers(config),
        "unrecognized": list(config.unknown_ids),
    }


def _jobs_section() -> dict[str, Any]:
    try:
        from .job_store import jobs_overview
    except ImportError:  # job store not shipped in this build
        return {"status": "missing", "db_path": str(_jobs_db_path()), "total": 0}
    return jobs_overview()


def _jobs_db_path() -> Path:
    return ConfigStore().base_dir / "jobs.sqlite3"


def _daemon_section() -> dict[str, Any]:
    """Daemon liveness from the pid file alone (no SQLite, no side effects)."""
    root = resolve_config_dir()
    pid_path = root / "daemon.pid"
    section: dict[str, Any] = {"running": False, "pid": None, "listening": False, "port": None}
    if not pid_path.exists():
        return section
    try:
        payload = json.loads(pid_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        section["stale_pid_file"] = True
        return section
    if not isinstance(payload, dict):
        section["stale_pid_file"] = True
        return section
    pid = payload.get("pid")
    if isinstance(pid, int) and process_alive(pid, payload.get("started_at")):
        section["running"] = True
        section["pid"] = pid
        port = payload.get("listen_port")
        if isinstance(port, int):
            section["listening"] = True
            section["port"] = port
    else:
        section["stale_pid_file"] = True
    return section
