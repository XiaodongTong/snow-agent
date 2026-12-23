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

_CDP_ATTACH_RE = re.compile(r"--cdp=([A-Za-z0-9._:/-]+)")
_EXT_ATTACH_RE = re.compile(r"--extension(?:=([A-Za-z0-9._-]+))?")
_BULLET_NAME_RE = re.compile(r"^-\s+([A-Za-z0-9._-]+)\s*:\s*$")
_DATA_DIR_RE = re.compile(r"data-dir\s*:\s*(.+)$", re.IGNORECASE)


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
            os.chmod(tmp_path, 0o600)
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
    current_name: str | None = None
    current_data_dir: str | None = None
    seen_targets: set[tuple[str, str]] = set()

    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#"):
            section = line.lstrip("#").strip().lower()
            current_name = None
            current_data_dir = None
            continue

        bullet = _BULLET_NAME_RE.match(line)
        if bullet:
            current_name = bullet.group(1)
            current_data_dir = None
            if "attach" not in section and "available" not in section:
                active_sessions.append({"name": current_name, "attached": False})
            continue

        lower = line.lower()
        data_match = _DATA_DIR_RE.search(line)
        if data_match:
            current_data_dir = data_match.group(1).strip()
            continue

        if "attach" not in section and "available" not in section and active_sessions:
            if "attached" in lower:
                active_sessions[-1]["attached"] = True
            if "browser-type:" in lower or "browser:" in lower:
                active_sessions[-1]["browser"] = line.split(":", 1)[1].strip()
            if "status:" in lower:
                active_sessions[-1]["status"] = line.split(":", 1)[1].strip()
            continue

        if "chrome://inspect/#remote-debugging" in lower and "attach" in lower:
            needs_enable.append(
                {
                    "channel": current_name or "chrome",
                    "data_dir": current_data_dir,
                    "hint": "chrome://inspect/#remote-debugging",
                }
            )
            continue

        cdp_match = _CDP_ATTACH_RE.search(line)
        if cdp_match and "attach" in lower:
            channel = cdp_match.group(1)
            key = ("cdp", channel)
            if key not in seen_targets:
                seen_targets.add(key)
                attachable.append(
                    AttachTarget(
                        mode="cdp",
                        channel=channel,
                        attach_arg=f"--cdp={channel}",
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
                    "hint": "chrome://inspect/#remote-debugging",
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
            text=True,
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
    return {
        "probed": proc.returncode == 0,
        "error": None if proc.returncode == 0 else f"exit code {proc.returncode}",
        **parsed,
    }


def _select_attach_targets(probe: dict[str, Any], mode: str) -> list[AttachTarget]:
    """Return candidate targets ordered by preference for ``mode``."""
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


def connect_instructions(mode: str) -> list[str]:
    """Minimal user-facing instructions for enabling real-browser attachment."""
    if mode == "extension":
        return [
            "Install and enable the Playwright Bridge extension in Chrome/Edge.",
            "Keep your browser open with the profile you want to reuse.",
        ]
    steps = [
        "Open chrome://inspect/#remote-debugging in Chrome and check 'Allow remote debugging'.",
    ]
    if mode == "auto":
        steps.append(
            "Or install the Playwright Bridge extension and run"
            " 'snow browser connect --mode extension'."
        )
    return steps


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
            text=True,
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

    instructions = connect_instructions(clean_mode)
    started = time.monotonic()
    deadline = started + max(0.0, wait_s)
    notified_waiting = False
    last_error: str | None = None

    while True:
        probe = probe_attachable_browsers(cli, node=node, base_dir=base_dir, timeout_s=5.0)
        candidates = _select_attach_targets(probe, clean_mode)
        for target in candidates:
            ok, detail = _attempt_attach(
                cli,
                node,
                session=clean_session,
                sdir=sdir,
                target=target,
                config_path=config_path,
                timeout_s=10.0,
            )
            if ok:
                _write_session_state(
                    sdir,
                    {
                        "attached": True,
                        "mode": target.mode,
                        "channel": target.channel,
                        "attach_arg": target.attach_arg,
                    },
                )
                return {
                    "connected": True,
                    "mode": target.mode,
                    "channel": target.channel,
                    "attach_arg": target.attach_arg,
                    "session": clean_session,
                    "session_dir": str(sdir),
                    "bootstrapped": bootstrapped,
                    "detail": detail,
                }
            last_error = detail

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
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
    if last_error:
        msg += f" Last attach attempt failed: {last_error}"
    raise SnowError(
        code,
        msg,
        next_steps=(
            *instructions,
            "Re-run 'snow browser connect' after enabling remote debugging.",
            "Or run 'snow browser run --isolated -- open <url>' for an isolated session.",
        ),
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
        if token in ("-s", "--session", "--config"):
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


def _session_is_active_attached(
    session: str,
    state: dict[str, Any],
    probe: dict[str, Any],
) -> bool:
    active_sessions = probe.get("active_sessions") or []
    for item in active_sessions:
        if isinstance(item, dict) and item.get("name") == session:
            if item.get("attached") or state.get("attached"):
                return True
    return False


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
    probe: dict[str, Any] | None = None

    # Safety guard: refuse close / close-all if attached to real browser.
    if subcommand in _CLOSE_COMMANDS:
        probe = probe_attachable_browsers(cli, node=node, base_dir=base_dir, timeout_s=5.0)
        is_attached = (
            bool(state.get("attached"))
            or _session_is_active_attached(clean_session, state, probe)
            or (subcommand == "close-all" and _any_session_attached(base_dir, probe))
        )
        if is_attached:
            raise SnowError(
                "browser_attached_close_blocked",
                f"Refusing to run '{subcommand}' while attached to a real browser"
                " because it would close the user's browser process.",
                next_steps=(
                    "Use 'snow browser run -- tab-close' to close only the current tab.",
                    "Use 'snow browser run -- detach' to disconnect without closing the browser.",
                ),
                details={
                    "command": subcommand,
                    "session": clean_session,
                    "mode": state.get("mode") or "attached",
                },
            )

    mode = "isolated"
    if effective_attach != "none":
        if probe is None:
            probe = probe_attachable_browsers(cli, node=node, base_dir=base_dir, timeout_s=5.0)

        already_attached = _session_is_active_attached(clean_session, state, probe)
        recorded_mode = str(state.get("mode") or "")
        if already_attached and (
            effective_attach == "auto" or recorded_mode == effective_attach
        ):
            mode = recorded_mode if recorded_mode in ("cdp", "extension") else "cdp"
        elif subcommand == "attach":
            # User explicitly invoked playwright-cli attach; let it run directly.
            if any(a.startswith("--cdp") for a in raw_args):
                mode = "cdp"
            elif any(a.startswith("--extension") for a in raw_args):
                mode = "extension"
            else:
                mode = effective_attach if effective_attach in ("cdp", "extension") else "cdp"
        else:
            candidates = _select_attach_targets(probe, effective_attach)
            attached_target: AttachTarget | None = None
            last_attach_error: str | None = None
            for target in candidates:
                ok, detail = _attempt_attach(
                    cli,
                    node,
                    session=clean_session,
                    sdir=sdir,
                    target=target,
                    config_path=config_path,
                    timeout_s=8.0,
                )
                if ok:
                    attached_target = target
                    break
                last_attach_error = detail

            if attached_target is not None:
                mode = attached_target.mode
                _write_session_state(
                    sdir,
                    {
                        "attached": True,
                        "mode": attached_target.mode,
                        "channel": attached_target.channel,
                        "attach_arg": attached_target.attach_arg,
                    },
                )
            elif effective_attach in ("cdp", "extension"):
                reason = f" ({last_attach_error})" if last_attach_error else ""
                raise SnowError(
                    "browser_not_attachable",
                    f"No attachable real browser available for --attach {effective_attach}"
                    f"{reason}.",
                    next_steps=(
                        f"Run 'snow browser connect --mode {effective_attach}' first.",
                        "Or pass '--isolated' to run in an isolated browser session.",
                    ),
                    details={"attach": effective_attach, "session": clean_session},
                )
            else:
                mode = "isolated"

    # Build final playwright-cli argv.
    cmd: list[str] = [str(cli.path)]
    if subcommand not in _SESSIONLESS_SUBCOMMANDS and not _args_specify_option(
        raw_args, ("-s", "--session")
    ):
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
            text=True,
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

    if subcommand == "detach" and proc.returncode == 0:
        _write_session_state(sdir, {"attached": False, "mode": "isolated"})
    elif subcommand == "attach" and proc.returncode == 0 and mode in ("cdp", "extension"):
        _write_session_state(sdir, {"attached": True, "mode": mode})
    elif mode == "isolated" and not state.get("attached"):
        _write_session_state(sdir, {"attached": False, "mode": "isolated"})

    return {
        "mode": mode,
        "attached": mode != "isolated",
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
