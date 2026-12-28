"""Browser session isolation, real-Chrome attach probing, execution and cleanup.

All Playwright CLI invocations execute with ``cwd`` set to
``<config_dir>/browser/sessions/<session>/`` so ``.playwright-cli/`` snapshots
and screenshots never touch the user's git workspace. When attached to the
user's real Chrome/Edge instance, process-closing commands (``close``,
``close-all``) are blocked so Snow never terminates the user's browser.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import platform_fs as fs
from . import platform_proc as pp
from .browser_runtime import (
    NodeInfo,
    PlaywrightCliInfo,
    _atomic_write_json,
    browser_root_dir,
    browser_sessions_root,
    detect_node,
    detect_playwright_cli,
    detect_system_browsers,
    ensure_runtime_ready,
    managed_cli_config_path,
    read_config_channel,
    subprocess_env_for_node,
)
from .config import ensure_state_layout, resolve_config_dir
from .errors import SnowError
from .util import parse_duration

DEFAULT_SESSION_NAME = "default"
ATTACH_MODES = ("auto", "cdp", "extension", "none")
CONNECT_MODES = ("auto", "cdp", "extension")

_SESSION_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_STATE_FILENAME = ".snow-browser-state.json"
_ARTIFACT_SUFFIXES = (".yml", ".yaml", ".png")
_CLOSE_COMMANDS = frozenset({"close", "close-all"})
_CONFIG_SUBCOMMANDS = frozenset({"open", "attach"})
_SESSIONLESS_SUBCOMMANDS = frozenset({"list", "close-all", "install-browser"})
_LAUNCH_VALUE_OPTIONS = frozenset({"--browser", "--config", "--device", "--idle-timeout", "--profile"})

_CDP_ATTACH_RE = re.compile(r'--cdp=(?:"([^"\r\n]+)"|([A-Za-z0-9._:/-]+))')
_EXT_ATTACH_RE = re.compile(r"--extension(?:=([A-Za-z0-9._-]+))?")
_BULLET_NAME_RE = re.compile(r"^-\s+([A-Za-z0-9._-]+)\s*:\s*$")
_DATA_DIR_RE = re.compile(r"data-dir\s*:\s*(.+)$", re.IGNORECASE)
_DEBUG_PAGES = {
    "chrome": "chrome://inspect/#remote-debugging",
    "msedge": "edge://inspect/#remote-debugging",
}


@dataclass(frozen=True)
class AttachTarget:
    """One live attachable browser target discovered via ``playwright-cli list --all``."""

    mode: str  # "cdp" | "extension"
    channel: str
    attach_arg: str
    data_dir: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "channel": self.channel,
            "attach_arg": self.attach_arg,
            "data_dir": self.data_dir,
        }


# ---- Validation & paths -------------------------------------------------------


def validate_session_name(name: str | None) -> str:
    """Validate a browser session name; defaults to ``default`` when omitted."""
    if name is None or not name.strip():
        return DEFAULT_SESSION_NAME
    value = name.strip()
    if (
        value in (".", "..")
        or _CONTROL_RE.search(value)
        or _SESSION_NAME_RE.match(value) is None
    ):
        raise SnowError(
            "invalid_browser_session",
            f"Invalid browser session name {name!r}.",
            next_steps=(
                "Use 1-64 characters: letters, digits, '.', '_' or '-',"
                " starting with a letter or digit.",
            ),
        )
    return value


def validate_attach_mode(mode: str | None) -> str:
    value = (mode or "auto").strip().lower()
    if value not in ATTACH_MODES:
        raise SnowError(
            "invalid_option_value",
            f"Invalid --attach value {mode!r}; expected one of: {', '.join(ATTACH_MODES)}.",
            next_steps=("Use --attach auto, --attach cdp, --attach extension, or --attach none.",),
        )
    return value


def validate_connect_mode(mode: str | None) -> str:
    value = (mode or "auto").strip().lower()
    if value not in CONNECT_MODES:
        raise SnowError(
            "invalid_option_value",
            f"Invalid --mode value {mode!r}; expected one of: {', '.join(CONNECT_MODES)}.",
            next_steps=("Use --mode auto, --mode cdp, or --mode extension.",),
        )
    return value


def parse_wait_duration(value: str | float | int | None, *, default: float = 60.0) -> float:
    """Parse ``--wait`` seconds, allowing ``0`` / ``0s`` for an immediate probe."""
    if value is None:
        return default
    if isinstance(value, (int, float)):
        if value < 0:
            raise SnowError(
                "invalid_duration",
                "Wait duration must be zero or positive.",
                next_steps=("Use --wait 0s for immediate probe or --wait 60s to poll.",),
            )
        return float(value)
    text = str(value).strip().lower()
    if text in ("0", "0s", "0m", "0h", "0.0", "0.0s"):
        return 0.0
    return parse_duration(text)


def session_dir(name: str = DEFAULT_SESSION_NAME, *, base_dir: str | Path | None = None) -> Path:
    clean = validate_session_name(name)
    return browser_sessions_root(base_dir) / clean


def _state_path(sdir: Path) -> Path:
    return sdir / _STATE_FILENAME


def _read_session_state(sdir: Path) -> dict[str, Any]:
    path = _state_path(sdir)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_session_state(sdir: Path, state: dict[str, Any]) -> None:
    payload = {
        **state,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    _atomic_write_json(_state_path(sdir), payload)


def _sync_session_config(sdir: Path, config_path: Path) -> None:
    """Mirror managed ``cli.config.json`` into ``<session_dir>/.playwright/cli.config.json``."""
    if not config_path.is_file():
        return
    dest_dir = sdir / ".playwright"
    dest_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    dest = dest_dir / "cli.config.json"
    try:
        raw = config_path.read_bytes()
        if dest.is_file() and dest.read_bytes() == raw:
            return
        fd, tmp_name = tempfile.mkstemp(prefix=".cli.config.", dir=str(dest_dir))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw)
                handle.flush()
            fs.chmod_private(tmp_path, 0o600)
            os.replace(tmp_path, dest)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
    except OSError:
        return


def list_session_dirs(base_dir: str | Path | None = None) -> list[dict[str, Any]]:
    """List managed browser session directories (strictly read-only)."""
    root = browser_sessions_root(base_dir)
    if not root.is_dir():
        return []
    entries: list[dict[str, Any]] = []
    for child in sorted(root.iterdir(), key=lambda p: p.name):
        if not child.is_dir() or child.name.startswith("."):
            continue
        state = _read_session_state(child)
        artifacts = [
            p
            for p in child.rglob("*")
            if p.is_file() and p.suffix.lower() in _ARTIFACT_SUFFIXES
        ]
        entries.append(
            {
                "name": child.name,
                "path": str(child),
                "artifact_count": len(artifacts),
                "attached": bool(state.get("attached")),
                "mode": state.get("mode") or ("isolated" if not state.get("attached") else None),
                "channel": state.get("channel"),
                "updated_at": state.get("updated_at"),
            }
        )
    return entries


# ---- Probing live attachable browsers -----------------------------------------


def parse_list_all_output(text: str) -> dict[str, Any]:
    """Parse ``playwright-cli list --all`` text (or JSON) output.

    Returns ``{attachable, needs_enable, active_sessions}``.
    """
    stripped = (text or "").strip()
    if stripped.startswith("{") or stripped.startswith("["):
        parsed = _parse_list_all_json(stripped)
        if parsed is not None:
            return parsed

    attachable: list[AttachTarget] = []
    needs_enable: list[dict[str, Any]] = []
    active_sessions: list[dict[str, Any]] = []

    section = ""
    workspace: str | None = None
    current_name: str | None = None
    current_data_dir: str | None = None
    seen_targets: set[tuple[str, str]] = set()

    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#"):
            section = line.lstrip("#").strip().lower()
            workspace = None
            current_name = None
            current_data_dir = None
            continue

        # list --all groups sessions by workspace, relative to the probe cwd.
        if section == "browsers" and line.endswith(":") and not line.startswith("- "):
            workspace = line[:-1]
            continue
        bullet = _BULLET_NAME_RE.match(line)
        if bullet:
            current_name = bullet.group(1)
            current_data_dir = None
            if "attach" not in section and "available" not in section:
                active_sessions.append({"name": current_name, "attached": False})
                if workspace:
                    active_sessions[-1]["workspace"] = workspace
            continue

        lower = line.lower()
        data_match = _DATA_DIR_RE.search(line)
        if data_match:
            current_data_dir = data_match.group(1).strip()
            continue

        if "attach" not in section and "available" not in section and active_sessions:
            if "(attached)" in lower:
                active_sessions[-1]["attached"] = True
            if "browser-type:" in lower or "browser:" in lower:
                active_sessions[-1]["browser"] = line.split(":", 1)[1].strip()
            if "status:" in lower:
                active_sessions[-1]["status"] = line.split(":", 1)[1].strip()
            continue

        debug_page = next((url for url in _DEBUG_PAGES.values() if url in lower), None)
        if debug_page and "attach" in lower:
            needs_enable.append(
                {
                    "channel": current_name or "chrome",
                    "data_dir": current_data_dir,
                    "hint": debug_page,
                }
            )
            continue

        cdp_match = _CDP_ATTACH_RE.search(line)
        if cdp_match and "attach" in lower:
            endpoint = cdp_match.group(1) or cdp_match.group(2)
            if _CONTROL_RE.search(endpoint):
                continue
            mode = "extension" if endpoint.startswith("extension://") else "cdp"
            channel = endpoint.removeprefix("remote-debugging://")
            if mode == "extension":
                channel = endpoint.removeprefix("extension://").split("/", 1)[0]
            key = (mode, endpoint)
            if key not in seen_targets:
                seen_targets.add(key)
                attachable.append(
                    AttachTarget(
                        mode=mode,
                        channel=channel,
                        attach_arg=f"--cdp={endpoint}",
                        data_dir=current_data_dir,
                    )
                )
            continue

        ext_match = _EXT_ATTACH_RE.search(line)
        if ext_match and "attach" in lower:
            channel = ext_match.group(1) or current_name or "chrome"
            ext_val = ext_match.group(1)
            attach_arg = f"--extension={ext_val}" if ext_val else "--extension"
            key = ("extension", channel)
            if key not in seen_targets:
                seen_targets.add(key)
                attachable.append(
                    AttachTarget(
                        mode="extension",
                        channel=channel,
                        attach_arg=attach_arg,
                        data_dir=current_data_dir,
                    )
                )
            continue

    return {
        "attachable": [t.to_dict() for t in attachable],
        "needs_enable": needs_enable,
        "active_sessions": active_sessions,
    }


def _parse_list_all_json(text: str) -> dict[str, Any] | None:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    attachable: list[dict[str, Any]] = []
    needs_enable: list[dict[str, Any]] = []
    active_sessions: list[dict[str, Any]] = []

    for item in payload.get("sessions") or []:
        if isinstance(item, dict) and item.get("name"):
            active_sessions.append(
                {
                    "name": str(item["name"]),
                    "attached": bool(item.get("attached")),
                    "status": item.get("status"),
                    "browser": item.get("browser"),
                }
            )
    for item in payload.get("browsers") or payload.get("attachable") or []:
        if not isinstance(item, dict):
            continue
        channel = str(item.get("channel") or item.get("name") or "chrome")
        data_dir = item.get("dataDir") or item.get("data_dir")
        if item.get("cdp") or item.get("mode") == "cdp":
            attachable.append(
                AttachTarget(
                    mode="cdp",
                    channel=channel,
                    attach_arg=f"--cdp={channel}",
                    data_dir=data_dir,
                ).to_dict()
            )
        elif item.get("extension") or item.get("mode") == "extension":
            attachable.append(
                AttachTarget(
                    mode="extension",
                    channel=channel,
                    attach_arg=f"--extension={channel}",
                    data_dir=data_dir,
                ).to_dict()
            )
        elif item.get("needsRemoteDebugging"):
            needs_enable.append(
                {
                    "channel": channel,
                    "data_dir": data_dir,
                    "hint": _DEBUG_PAGES.get(channel, _DEBUG_PAGES["chrome"]),
                }
            )
    return {
        "attachable": attachable,
        "needs_enable": needs_enable,
        "active_sessions": active_sessions,
    }


def probe_attachable_browsers(
    cli: PlaywrightCliInfo,
    node: NodeInfo | None = None,
    *,
    base_dir: str | Path | None = None,
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    """Run ``playwright-cli list --all`` with bounded timeout (never creates files)."""
    if cli.source == "missing" or not cli.path:
        return {
            "probed": False,
            "error": "playwright-cli is not installed",
            "attachable": [],
            "needs_enable": [],
            "active_sessions": [],
        }

    root = browser_root_dir(base_dir)
    cwd = str(root) if root.is_dir() else tempfile.gettempdir()
    env = subprocess_env_for_node(node)
    try:
        proc = subprocess.run(
            [cli.path, "list", "--all"],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired:
        return {
            "probed": False,
            "error": f"playwright-cli list --all timed out after {timeout_s:g}s",
            "attachable": [],
            "needs_enable": [],
            "active_sessions": [],
        }
    except OSError as err:
        return {
            "probed": False,
            "error": str(err),
            "attachable": [],
            "needs_enable": [],
            "active_sessions": [],
        }

    combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part)
    if proc.returncode != 0 and not combined.strip():
        return {
            "probed": False,
            "error": f"playwright-cli list --all exited with status {proc.returncode}",
            "attachable": [],
            "needs_enable": [],
            "active_sessions": [],
        }

    parsed = parse_list_all_output(combined)
    for item in parsed["active_sessions"]:
        if item.get("workspace"):
            item["workspace"] = str((Path(cwd) / item["workspace"]).resolve())
    return {
        "probed": proc.returncode == 0,
        "error": None if proc.returncode == 0 else f"exit code {proc.returncode}",
        **parsed,
    }


def _select_attach_targets(probe: dict[str, Any], mode: str) -> list[AttachTarget]:
    """Return candidate targets ordered by preference for ``mode``."""
    if probe.get("probed") is False:
        return []
    raw = probe.get("attachable") or []
    targets = [
        AttachTarget(
            mode=str(item["mode"]),
            channel=str(item["channel"]),
            attach_arg=str(item["attach_arg"]),
            data_dir=item.get("data_dir"),
        )
        for item in raw
        if isinstance(item, dict) and item.get("mode") and item.get("attach_arg")
    ]
    if mode in ("cdp", "extension"):
        targets = [t for t in targets if t.mode == mode]

    def sort_key(target: AttachTarget) -> tuple[int, int, str]:
        mode_rank = 0 if target.mode == "cdp" else 1
        channel_rank = 0 if target.channel == "chrome" else (1 if target.channel == "msedge" else 2)
        return (mode_rank, channel_rank, target.channel)

    return sorted(targets, key=sort_key)


# ---- Status -------------------------------------------------------------------


def get_browser_status(
    *,
    base_dir: str | Path | None = None,
    probe_timeout_s: float = 5.0,
) -> dict[str, Any]:
    """Inspect Node, ``playwright-cli``, system Chrome/Edge, live targets and sessions."""
    node = detect_node(base_dir)
    cli = detect_playwright_cli(base_dir, node=node if node.meets_requirement else None)
    browsers = detect_system_browsers()
    cfg_path = managed_cli_config_path(base_dir)
    cfg_exists = cfg_path.is_file()
    channel = read_config_channel(cfg_path) if cfg_exists else None
    live_probe = probe_attachable_browsers(
        cli,
        node=node if node.meets_requirement else None,
        base_dir=base_dir,
        timeout_s=probe_timeout_s,
    )
    sessions = list_session_dirs(base_dir)
    for entry in sessions:
        entry["attached"] = _live_attachment(Path(entry["path"]), live_probe)
    return {
        "ready": bool(node.meets_requirement and cli.source != "missing"),
        "node": node.to_dict(),
        "playwright_cli": cli.to_dict(),
        "system_browsers": [b.to_dict() for b in browsers],
        "config": {
            "path": str(cfg_path),
            "exists": cfg_exists,
            "preferred_channel": channel,
        },
        "live_probe": live_probe,
        "sessions_dir": str(browser_sessions_root(base_dir)),
        "sessions": sessions,
    }


# ---- Connect ------------------------------------------------------------------


def _debug_channel(probe: dict[str, Any]) -> str:
    channels = {item["channel"] for item in probe.get("needs_enable", [])}
    return next((name for name in _DEBUG_PAGES if name in channels), "chrome")


def connect_instructions(mode: str, probe: dict[str, Any]) -> list[str]:
    """Only browser-side steps require human intervention."""
    if probe.get("probed") is False:
        return ["Browser discovery failed. Check the browser runtime and retry discovery."]
    if _select_attach_targets(probe, mode):
        return ["Approve the connection prompt in the browser you want to use."]
    if mode == "extension":
        return [
            "Enable the Playwright Bridge extension in your usual Chrome/Edge profile.",
            "Keep the browser open and approve the connection prompt.",
        ]
    url = _DEBUG_PAGES[_debug_channel(probe)]
    return [
        f"Enable 'Allow remote debugging' at {url} in your usual browser.",
        "Approve the connection prompt when it appears.",
    ]


def _open_debug_settings(probe: dict[str, Any]) -> None:
    """Request one settings tab in the installed browser, without changing its flags."""
    channel = _debug_channel(probe)
    for browser in detect_system_browsers():
        if browser.channel == channel:
            try:
                pp.spawn_detached(
                    [browser.path, _DEBUG_PAGES[channel]],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except OSError:
                pass  # The instructions include the manual address as a fallback.
            return


def _attempt_attach(
    cli: PlaywrightCliInfo,
    node: NodeInfo,
    *,
    session: str,
    sdir: Path,
    target: AttachTarget,
    config_path: Path,
    timeout_s: float = 10.0,
) -> tuple[bool, str]:
    """Run ``playwright-cli -s=<session> attach <attach_arg>`` and return ``(ok, detail)``."""
    argv = [
        str(cli.path),
        f"-s={session}",
        "attach",
        target.attach_arg,
        f"--config={config_path}",
    ]
    env = subprocess_env_for_node(node)
    try:
        proc = subprocess.run(
            argv,
            cwd=str(sdir),
            env=env,
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired:
        return False, f"attach {target.attach_arg} timed out after {timeout_s:g}s"
    except OSError as err:
        return False, str(err)
    if proc.returncode == 0:
        return True, (proc.stdout or "").strip()
    detail = (proc.stderr or proc.stdout or "").strip()
    return False, detail or f"attach exited with status {proc.returncode}"


def _live_attachment(sdir: Path, probe: dict[str, Any]) -> bool:
    # An old state file or a namesake in a different workspace is not evidence.
    workspace = str(sdir.resolve())
    return bool(probe.get("probed")) and any(
        item.get("name") == sdir.name and item.get("attached")
        and item.get("status") in (None, "open")
        and item.get("workspace", workspace) == workspace
        for item in probe.get("active_sessions", [])
    )


def _attach_once(
    cli: PlaywrightCliInfo,
    node: NodeInfo,
    config_path: Path,
    sdir: Path,
    mode: str,
    probe: dict[str, Any],
) -> tuple[dict[str, Any] | None, str]:
    state = _read_session_state(sdir)
    if _live_attachment(sdir, probe) and state.get("mode") in ("cdp", "extension") and (
        mode == "auto" or state.get("mode") == mode
    ):
        return state, ""

    detail = probe.get("error") or ""
    for target in _select_attach_targets(probe, mode):
        ok, detail = _attempt_attach(
            cli, node, session=sdir.name, sdir=sdir, target=target, config_path=config_path,
        )
        if ok:
            state = {
                "attached": True,
                "mode": target.mode,
                "channel": target.channel,
                "attach_arg": target.attach_arg,
            }
            _write_session_state(sdir, state)
            return state, detail
    return None, detail


def connect_browser(
    *,
    mode: str = "auto",
    wait_s: float = 60.0,
    session: str = DEFAULT_SESSION_NAME,
    base_dir: str | Path | None = None,
    poll_interval_s: float = 1.5,
    on_waiting: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Guide and optionally wait to attach to the user's real Chrome/Edge."""
    clean_mode = validate_connect_mode(mode)
    clean_session = validate_session_name(session)
    node, cli, config_path, bootstrapped = ensure_runtime_ready(base_dir)

    config_root = resolve_config_dir(base_dir)
    ensure_state_layout(config_root)
    sdir = session_dir(clean_session, base_dir=base_dir)
    sdir.mkdir(parents=True, exist_ok=True, mode=0o700)
    _sync_session_config(sdir, config_path)

    started = time.monotonic()
    deadline = started + max(0.0, wait_s)
    notified_waiting = False
    opened_settings = False

    while True:
        probe = probe_attachable_browsers(cli, node=node, base_dir=base_dir, timeout_s=5.0)
        attached, detail = _attach_once(cli, node, config_path, sdir, clean_mode, probe)
        if attached:
            return {
                "connected": True,
                "mode": attached["mode"],
                "channel": attached.get("channel"),
                "attach_arg": attached.get("attach_arg"),
                "session": clean_session,
                "session_dir": str(sdir),
                "bootstrapped": bootstrapped,
                "detail": detail,
            }

        instructions = connect_instructions(clean_mode, probe)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if (
            not opened_settings and clean_mode != "extension" and probe.get("probed")
            and probe.get("needs_enable") and not _select_attach_targets(probe, clean_mode)
        ):
            _open_debug_settings(probe)
            opened_settings = True
        if not notified_waiting:
            notified_waiting = True
            if on_waiting is not None:
                on_waiting(
                    {
                        "mode": clean_mode,
                        "wait_s": wait_s,
                        "instructions": instructions,
                    }
                )
        time.sleep(min(poll_interval_s, max(0.05, remaining)))

    code = "browser_connect_timeout" if wait_s > 0 else "browser_not_attachable"
    waited = round(time.monotonic() - started, 2)
    msg = (
        f"Timed out after {waited:g}s waiting for an attachable browser (mode: {clean_mode})."
        if wait_s > 0
        else f"No attachable browser is ready (mode: {clean_mode})."
    )
    if detail:
        msg += f" Last attach attempt failed: {detail}"
    raise SnowError(
        code,
        msg,
        next_steps=tuple(instructions),
        details={
            "mode": clean_mode,
            "session": clean_session,
            "waited_s": waited,
            "instructions": instructions,
        },
    )


# ---- Run ----------------------------------------------------------------------


def _extract_pw_subcommand(args: Sequence[str]) -> str | None:
    """Return the first positional subcommand in playwright-cli args."""
    skip_next = False
    for token in args:
        if skip_next:
            skip_next = False
            continue
        if token in _LAUNCH_VALUE_OPTIONS or token in ("-s", "--session"):
            skip_next = True
            continue
        if token.startswith("-"):
            continue
        return token.lower()
    return None


def _args_specify_option(args: Sequence[str], names: tuple[str, ...]) -> bool:
    for token in args:
        for name in names:
            if token == name or token.startswith(name + "="):
                return True
    return False


def _snapshot_artifacts(root: Path) -> dict[str, tuple[int, int]]:
    """Map resolved artifact paths under ``root`` to ``(mtime_ns, size)``."""
    found: dict[str, tuple[int, int]] = {}
    if not root.is_dir():
        return found
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in _ARTIFACT_SUFFIXES:
            continue
        try:
            st = path.stat()
        except OSError:
            continue
        found[str(path.resolve())] = (st.st_mtime_ns, st.st_size)
    return found


def _any_session_attached(
    base_dir: str | Path | None,
    probe: dict[str, Any] | None = None,
) -> bool:
    for entry in list_session_dirs(base_dir):
        if entry.get("attached"):
            return True
    if probe:
        for active in probe.get("active_sessions") or []:
            if isinstance(active, dict) and active.get("attached"):
                return True
    return False


def _attached_tab_args(args: list[str]) -> list[str]:
    # Playwright "open" stops even an attached session and launches a new one.
    # A real browser already has a window. Preserve its current tab and profile.
    result = []
    for arg in args:
        if arg == "--headed":
            continue
        option = arg.split("=", 1)[0]
        if option in _LAUNCH_VALUE_OPTIONS or option in ("--mobile", "--persistent"):
            raise SnowError(
                "invalid_arguments",
                "Cannot change the launch configuration of an existing browser.",
                next_steps=("Use open with just the URL to create a tab in the current browser.",),
            )
        result.append(arg)
    index = next(i for i, arg in enumerate(result) if arg.lower() == "open")
    result[index] = "tab-new"
    return result


def run_browser_command(
    args: Sequence[str],
    *,
    session: str = DEFAULT_SESSION_NAME,
    attach: str = "auto",
    isolated: bool = False,
    base_dir: str | Path | None = None,
    timeout_s: float = 120.0,
) -> dict[str, Any]:
    """Execute one ``playwright-cli`` command with isolation, attach & safety guards."""
    raw_args = [str(a) for a in args]
    if not raw_args:
        raise SnowError(
            "invalid_arguments",
            "No playwright-cli command was provided.",
            next_steps=(
                "Pass a command after 'snow browser run', e.g."
                " snow browser run -- open https://example.com",
            ),
        )

    clean_session = validate_session_name(session)
    clean_attach = validate_attach_mode(attach)
    effective_attach = "none" if isolated else clean_attach

    node, cli, config_path, bootstrapped = ensure_runtime_ready(base_dir)

    config_root = resolve_config_dir(base_dir)
    ensure_state_layout(config_root)
    sdir = session_dir(clean_session, base_dir=base_dir)
    sdir.mkdir(parents=True, exist_ok=True, mode=0o700)
    _sync_session_config(sdir, config_path)

    subcommand = _extract_pw_subcommand(raw_args)
    state = _read_session_state(sdir)
    if _args_specify_option(raw_args, ("-s", "--session")):
        raise SnowError("invalid_arguments", "Specify --session on snow browser run before '--'.")
    probe = probe_attachable_browsers(cli, node=node, base_dir=base_dir, timeout_s=5.0)
    live = _live_attachment(sdir, probe)
    if subcommand in _CLOSE_COMMANDS and (
        live or state.get("attached")
        or (subcommand == "close-all" and _any_session_attached(base_dir, probe))
    ):
        raise SnowError(
            "browser_attached_close_blocked",
            f"Refusing to run '{subcommand}' while attached to a real browser.",
            next_steps=(
                "Use 'snow browser run -- tab-close' only for a tab created for this task.",
                "Use 'snow browser run -- detach' to disconnect without closing the browser.",
            ),
            details={"command": subcommand, "session": clean_session},
        )

    mode = "isolated"
    informational = subcommand in ("list", "install-browser") or any(
        arg in ("--help", "-h", "--version") for arg in raw_args
    )
    if informational:
        mode = "none"
    elif effective_attach == "none":
        if live or state.get("attached") or subcommand == "attach":
            raise SnowError(
                "invalid_arguments",
                "An isolated command cannot use an attached session.",
                next_steps=("Choose a separate --session name for the isolated browser.",),
            )
    elif subcommand in _CLOSE_COMMANDS:
        # Never create a connection just to close it.
        mode = "none"
    elif subcommand == "attach":
        mode = "extension" if any(
            a.startswith(("--extension", "--cdp=extension://")) for a in raw_args
        ) else "cdp"
    elif subcommand == "detach":
        mode = str(state.get("mode") or "none")
    else:
        if _args_specify_option(raw_args, ("--isolated-context",)):
            raise SnowError("invalid_arguments", "Cannot isolate a tab in a shared login session.")
        if subcommand == "open":
            raw_args = _attached_tab_args(raw_args)
            subcommand = "tab-new"
        attached, detail = _attach_once(cli, node, config_path, sdir, effective_attach, probe)
        if not attached:
            instructions = connect_instructions(effective_attach, probe)
            raise SnowError(
                "browser_not_attachable",
                "Could not connect to the user's browser." + (f" {detail}" if detail else ""),
                next_steps=(
                    f"Agent: run 'snow browser connect --session {clean_session} --mode"
                    f" {effective_attach}' and retry the pending action in that session.",
                    *instructions,
                ),
                details={
                    "attach": effective_attach,
                    "session": clean_session,
                    "instructions": instructions,
                },
            )
        mode = attached["mode"]

    # Build final playwright-cli argv.
    cmd: list[str] = [str(cli.path)]
    if subcommand not in _SESSIONLESS_SUBCOMMANDS:
        cmd.append(f"-s={clean_session}")
    cmd.extend(raw_args)
    if subcommand in _CONFIG_SUBCOMMANDS and not _args_specify_option(raw_args, ("--config",)):
        cmd.append(f"--config={config_path}")

    before = _snapshot_artifacts(sdir)
    env = subprocess_env_for_node(node)
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(sdir),
            env=env,
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired as err:
        raise SnowError(
            "browser_command_timeout",
            f"playwright-cli command timed out after {int(timeout_s)}s.",
            next_steps=(
                "Check 'snow browser status' or retry with a simpler action.",
            ),
            details={"session": clean_session, "mode": mode},
        ) from err
    except OSError as err:
        raise SnowError(
            "browser_exec_failed",
            f"Failed to execute playwright-cli at {cli.path}: {err}",
            next_steps=("Run 'snow browser setup --force' to repair the installation.",),
        ) from err

    after = _snapshot_artifacts(sdir)
    artifacts = sorted(
        path for path, sig in after.items() if before.get(path) != sig
    )

    if not informational and subcommand == "detach" and proc.returncode == 0:
        mode = "none"
        _write_session_state(sdir, {"attached": False, "mode": "isolated"})
    elif not informational and subcommand == "attach":
        if proc.returncode == 0:
            _write_session_state(sdir, {"attached": True, "mode": mode})
        else:
            mode = "none"
    elif mode == "isolated" and not state.get("attached"):
        _write_session_state(sdir, {"attached": False, "mode": "isolated"})

    return {
        "mode": mode,
        "attached": mode in ("cdp", "extension"),
        "session": clean_session,
        "session_dir": str(sdir),
        "exit_code": int(proc.returncode),
        "stdout": proc.stdout or "",
        "stderr": proc.stderr or "",
        "artifacts": artifacts,
        "bootstrapped": bootstrapped,
    }


# ---- Clean --------------------------------------------------------------------


def clean_browser_sessions(
    *,
    session: str | None = None,
    clean_all: bool = False,
    base_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Remove temporary session artifact dirs without ever closing real Chrome."""
    if session and clean_all:
        raise SnowError(
            "invalid_arguments",
            "Pass either --session NAME or --all, not both.",
            next_steps=(
                "Use 'snow browser clean --session NAME' or 'snow browser clean --all'.",
            ),
        )

    root = browser_sessions_root(base_dir)
    removed: list[str] = []
    missing: list[str] = []

    if clean_all:
        if root.is_dir():
            for child in sorted(root.iterdir(), key=lambda p: p.name):
                if child.is_dir():
                    shutil.rmtree(child)
                    removed.append(child.name)
    else:
        target_name = validate_session_name(session)
        target_dir = root / target_name
        if target_dir.is_dir():
            shutil.rmtree(target_dir)
            removed.append(target_name)
        else:
            missing.append(target_name)

    return {
        "sessions_dir": str(root),
        "removed": removed,
        "missing": missing,
        "removed_count": len(removed),
    }
