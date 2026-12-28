"""Managed Node LTS runtime, ``@playwright/cli`` bootstrap and browser detection.

Everything managed by Snow lives under the active configuration directory:

- ``<config_dir>/runtime/node/`` — portable official Node LTS (downloaded and
  SHA-256 verified only when system ``node`` is missing or below v20)
- ``<config_dir>/tools/playwright-cli/`` — local npm installation of
  ``@playwright/cli`` (never pollutes global npm)
- ``<config_dir>/browser/cli.config.json`` — default Playwright CLI config
  preferring an installed system Chrome or Edge channel

Read-only probes (:func:`detect_node`, :func:`detect_playwright_cli`,
:func:`detect_system_browsers`) never create files or hit the network.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import platform_fs as fs
from .config import ensure_state_layout, resolve_config_dir
from .errors import SnowError

MIN_NODE_MAJOR = 20
NODE_LTS_VERSION = "22.14.0"
NODE_DIST_BASE_URL = "https://nodejs.org/dist"

_NODE_VERSION_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")
_SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(\S+)$")


@dataclass(frozen=True)
class NodeInfo:
    """Detected Node.js runtime."""

    source: str  # "system" | "managed" | "missing"
    path: str | None = None
    version: str | None = None
    major: int | None = None
    meets_requirement: bool = False
    npm_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "path": self.path,
            "version": self.version,
            "major": self.major,
            "meets_requirement": self.meets_requirement,
            "npm_path": self.npm_path,
        }


@dataclass(frozen=True)
class PlaywrightCliInfo:
    """Detected ``playwright-cli`` executable."""

    source: str  # "system" | "managed" | "missing"
    path: str | None = None
    version: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "path": self.path,
            "version": self.version,
        }


@dataclass(frozen=True)
class BrowserBinaryInfo:
    """One detected system Chrome/Edge browser installation."""

    channel: str  # "chrome" | "msedge"
    name: str
    path: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "name": self.name,
            "path": self.path,
        }


# ---- Paths --------------------------------------------------------------------


def runtime_node_dir(base_dir: str | Path | None = None) -> Path:
    return resolve_config_dir(base_dir) / "runtime" / "node"


def managed_node_bin(base_dir: str | Path | None = None) -> Path:
    if sys.platform == "win32":
        return runtime_node_dir(base_dir) / "node.exe"
    return runtime_node_dir(base_dir) / "bin" / "node"


def managed_npm_bin(base_dir: str | Path | None = None) -> Path:
    if sys.platform == "win32":
        return runtime_node_dir(base_dir) / "npm.cmd"
    return runtime_node_dir(base_dir) / "bin" / "npm"


def playwright_tool_dir(base_dir: str | Path | None = None) -> Path:
    return resolve_config_dir(base_dir) / "tools" / "playwright-cli"


def managed_playwright_cli_bin(base_dir: str | Path | None = None) -> Path:
    cli = "playwright-cli.cmd" if sys.platform == "win32" else "playwright-cli"
    return playwright_tool_dir(base_dir) / "node_modules" / ".bin" / cli


def browser_root_dir(base_dir: str | Path | None = None) -> Path:
    return resolve_config_dir(base_dir) / "browser"


def managed_cli_config_path(base_dir: str | Path | None = None) -> Path:
    return browser_root_dir(base_dir) / "cli.config.json"


def browser_sessions_root(base_dir: str | Path | None = None) -> Path:
    return browser_root_dir(base_dir) / "sessions"


# ---- Detection (read-only, offline) -------------------------------------------


def parse_node_version(raw: str) -> tuple[str | None, int | None]:
    """Parse ``v22.14.0`` or ``22.14.0`` into ``('22.14.0', 22)``."""
    match = _NODE_VERSION_RE.search(raw or "")
    if match is None:
        return None, None
    major, minor, patch = match.groups()
    return f"{major}.{minor}.{patch}", int(major)


def _probe_binary_version(
    binary: str | Path,
    *,
    env: Mapping[str, str] | None = None,
    timeout_s: float = 5.0,
) -> str | None:
    try:
        proc = subprocess.run(
            [str(binary), "--version"],
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=timeout_s,
            env=dict(env) if env is not None else None,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    output = (proc.stdout or proc.stderr or "").strip()
    return output.splitlines()[0].strip() if output else None


def _npm_next_to_node(node_path: str) -> str | None:
    if sys.platform == "win32":
        for name in ("npm.cmd", "npm.exe"):
            candidate = Path(node_path).parent / name
            if candidate.is_file():
                return str(candidate)
        return shutil.which("npm")
    sibling = Path(node_path).resolve().parent / "npm"
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return str(sibling)
    sibling_unres = Path(node_path).parent / "npm"
    if sibling_unres.is_file() and os.access(sibling_unres, os.X_OK):
        return str(sibling_unres)
    return shutil.which("npm")


def _probe_node_at(source: str, binary: str | Path) -> NodeInfo | None:
    path_str = str(binary)
    if not (os.path.isfile(path_str) and os.access(path_str, os.X_OK)):
        return None
    raw = _probe_binary_version(path_str)
    version, major = parse_node_version(raw or "")
    meets = major is not None and major >= MIN_NODE_MAJOR
    npm_path = _npm_next_to_node(path_str)
    return NodeInfo(
        source=source,
        path=path_str,
        version=version,
        major=major,
        meets_requirement=meets,
        npm_path=npm_path,
    )


def detect_node(base_dir: str | Path | None = None) -> NodeInfo:
    """Detect system ``node >= 20`` or Snow's managed portable Node LTS."""
    system_path = shutil.which("node")
    system_info = _probe_node_at("system", system_path) if system_path else None
    if system_info is not None and system_info.meets_requirement:
        return system_info

    managed_path = managed_node_bin(base_dir)
    managed_info = _probe_node_at("managed", managed_path)
    if managed_info is not None and managed_info.meets_requirement:
        return managed_info

    if system_info is not None:
        return system_info
    if managed_info is not None:
        return managed_info
    return NodeInfo(source="missing")


def subprocess_env_for_node(
    node: NodeInfo | None = None,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build a subprocess env whose ``PATH`` starts with ``node``'s bin dir."""
    env = dict(os.environ if base_env is None else base_env)
    if node is not None and node.path:
        node_dir = str(Path(node.path).parent)
        path_key = "PATH"
        if os.name == "nt" and "PATH" not in env:
            for key in env:
                if key.upper() == "PATH":
                    path_key = key
                    break
        existing = env.get(path_key, "")
        parts = existing.split(os.pathsep) if existing else []
        if not parts or parts[0] != node_dir:
            env[path_key] = f"{node_dir}{os.pathsep}{existing}" if existing else node_dir
    return env


def detect_playwright_cli(
    base_dir: str | Path | None = None,
    *,
    node: NodeInfo | None = None,
    probe_version: bool = True,
) -> PlaywrightCliInfo:
    """Detect ``playwright-cli`` on ``PATH`` or in Snow's managed tool dir."""
    env = subprocess_env_for_node(node) if node is not None else None
    system_path = shutil.which("playwright-cli")
    if system_path:
        version = _probe_binary_version(system_path, env=env) if probe_version else None
        return PlaywrightCliInfo(source="system", path=system_path, version=version)

    managed_path = managed_playwright_cli_bin(base_dir)
    if managed_path.is_file() and os.access(managed_path, os.X_OK):
        version = _probe_binary_version(managed_path, env=env) if probe_version else None
        return PlaywrightCliInfo(source="managed", path=str(managed_path), version=version)

    return PlaywrightCliInfo(source="missing")


def detect_system_browsers() -> list[BrowserBinaryInfo]:
    """Detect installed system Chrome or Microsoft Edge binaries."""
    candidates: list[tuple[str, str, list[str]]] = []
    if sys.platform == "win32":
        for channel, name, vendor, product in (
            ("chrome", "Google Chrome", "Google", "Chrome"),
            ("msedge", "Microsoft Edge", "Microsoft", "Edge"),
        ):
            exe = f"{channel}.exe"
            paths = [
                str(Path(os.environ[key], vendor, product, "Application", exe))
                for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")
                if os.environ.get(key)
            ]
            if found_path := shutil.which(exe):
                paths.append(found_path)
            candidates.append((channel, name, paths))
    elif sys.platform == "darwin":
        home = Path.home()
        candidates = [
            (
                "chrome",
                "Google Chrome",
                [
                    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                    str(home / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
                ],
            ),
            (
                "msedge",
                "Microsoft Edge",
                [
                    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                    str(home / "Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
                ],
            ),
        ]
    else:
        candidates = [
            (
                "chrome",
                "Google Chrome",
                [
                    p
                    for p in (
                        shutil.which("google-chrome"),
                        shutil.which("google-chrome-stable"),
                        "/usr/bin/google-chrome",
                        "/usr/bin/google-chrome-stable",
                    )
                    if p
                ],
            ),
            (
                "msedge",
                "Microsoft Edge",
                [
                    p
                    for p in (
                        shutil.which("microsoft-edge"),
                        shutil.which("microsoft-edge-stable"),
                        "/usr/bin/microsoft-edge",
                        "/usr/bin/microsoft-edge-stable",
                    )
                    if p
                ],
            ),
        ]

    found: list[BrowserBinaryInfo] = []
    seen_channels: set[str] = set()
    for channel, name, paths in candidates:
        if channel in seen_channels:
            continue
        for candidate in paths:
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                found.append(BrowserBinaryInfo(channel=channel, name=name, path=candidate))
                seen_channels.add(channel)
                break
    return found


def preferred_browser_channel(browsers: list[BrowserBinaryInfo]) -> str | None:
    """Prefer system Chrome over Edge; return None when neither is installed."""
    channels = {b.channel for b in browsers}
    if "chrome" in channels:
        return "chrome"
    if "msedge" in channels:
        return "msedge"
    return None


# ---- Atomic file & Node download helpers --------------------------------------


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    data = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        fs.chmod_private(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _node_platform_arch(
    sys_platform: str | None = None,
    machine: str | None = None,
) -> tuple[str, str, str]:
    """Map current OS/arch to ``(os_name, arch_name, archive_ext)`` for Node dist."""
    plat = (sys_platform or sys.platform).lower()
    arch = (machine or platform.machine()).lower()
    if plat == "win32":
        if arch in ("x86_64", "amd64"):
            return "win", "x64", "zip"
        if arch in ("arm64", "aarch64"):
            return "win", "arm64", "zip"
    elif plat == "darwin":
        if arch in ("arm64", "aarch64"):
            return "darwin", "arm64", "tar.gz"
        if arch in ("x86_64", "amd64"):
            return "darwin", "x64", "tar.gz"
    elif plat.startswith("linux"):
        if arch in ("x86_64", "amd64"):
            return "linux", "x64", "tar.xz"
        if arch in ("arm64", "aarch64"):
            return "linux", "arm64", "tar.xz"
    raise SnowError(
        "browser_unsupported_platform",
        f"Automatic portable Node.js install is not supported on {plat}/{arch}.",
        next_steps=(
            "Install Node.js >= 20 manually so 'node' is on PATH, then re-run"
            " 'snow browser setup --no-install-node'.",
        ),
    )


def parse_sha256sums(text: str, filename: str) -> str | None:
    """Return the expected lowercase SHA-256 hex digest for ``filename``."""
    for line in text.splitlines():
        match = _SHA256_LINE_RE.match(line.strip())
        if match and match.group(2) == filename:
            return match.group(1).lower()
    return None


def _download_bytes(url: str, *, timeout_s: float = 60.0) -> bytes:
    """Download ``url`` into memory. ``httpx2`` loads lazily."""
    import httpx2

    try:
        with httpx2.Client(
            timeout=httpx2.Timeout(timeout_s, connect=15.0),
            follow_redirects=True,
        ) as client:
            response = client.get(url)
            response.raise_for_status()
            return response.content
    except Exception as err:  # noqa: BLE001 - network errors map to SnowError
        raise SnowError(
            "browser_download_failed",
            f"Failed to download {url}: {err}",
            next_steps=(
                "Check network connectivity, or install Node.js >= 20 manually and"
                " run 'snow browser setup --no-install-node'.",
            ),
        ) from err


def _download_to_file(url: str, dest: Path, *, timeout_s: float = 300.0) -> str:
    """Stream ``url`` to ``dest`` and return its SHA-256 hex digest."""
    import httpx2

    digest = hashlib.sha256()
    try:
        with httpx2.Client(
            timeout=httpx2.Timeout(timeout_s, connect=15.0),
            follow_redirects=True,
        ) as client:
            with client.stream("GET", url) as response:
                response.raise_for_status()
                with dest.open("wb") as handle:
                    for chunk in response.iter_bytes(chunk_size=65536):
                        handle.write(chunk)
                        digest.update(chunk)
    except Exception as err:  # noqa: BLE001 - network errors map to SnowError
        dest.unlink(missing_ok=True)
        raise SnowError(
            "browser_download_failed",
            f"Failed to download {url}: {err}",
            next_steps=(
                "Check network connectivity, or install Node.js >= 20 manually and"
                " run 'snow browser setup --no-install-node'.",
            ),
        ) from err
    return digest.hexdigest()


def _safe_extract_tar(archive_path: Path, target_dir: Path) -> None:
    """Extract a tar archive safely, rejecting path traversal and unsafe links."""
    root = target_dir.resolve()
    with tarfile.open(archive_path, "r:*") as tar:
        members = tar.getmembers()
        for member in members:
            if member.isdev() or member.isfifo():
                raise SnowError(
                    "browser_node_extract_failed",
                    f"Refusing to extract special file {member.name!r} from Node archive.",
                )
            member_path = (root / member.name).resolve()
            if member_path != root and root not in member_path.parents:
                raise SnowError(
                    "browser_node_extract_failed",
                    f"Refusing to extract path outside target directory: {member.name!r}.",
                )
            if member.issym() or member.islnk():
                link_base = member_path.parent if member.issym() else root
                link_target = (link_base / member.linkname).resolve()
                if link_target != root and root not in link_target.parents:
                    raise SnowError(
                        "browser_node_extract_failed",
                        f"Refusing to extract link escaping target directory: {member.name!r}.",
                    )
        use_filter = hasattr(tarfile, "tar_filter")
        for member in members:
            if use_filter:
                tar.extract(member, path=root, filter="tar")
            else:
                tar.extract(member, path=root)


def _safe_extract_zip(archive_path: Path, target_dir: Path) -> None:
    root = target_dir.resolve()
    try:
        with zipfile.ZipFile(archive_path) as archive:
            for item in archive.infolist():
                name = item.filename.replace("\\", "/")
                parts = name.rstrip("/").split("/")
                if (name.startswith("/") or ":" in name
                        or any(not part or part.endswith((".", " ")) for part in parts)
                        or stat.S_ISLNK(item.external_attr >> 16)
                        or not (root / name).resolve().is_relative_to(root)):
                    raise SnowError(
                        "browser_node_extract_failed", f"Unsafe Node archive entry {name!r}."
                    )
            archive.extractall(root)
    except zipfile.BadZipFile as err:
        raise SnowError("browser_node_extract_failed", "Invalid Node ZIP archive.") from err


def install_managed_node(
    base_dir: str | Path | None = None,
    *,
    version: str = NODE_LTS_VERSION,
    dist_base_url: str = NODE_DIST_BASE_URL,
) -> NodeInfo:
    """Download, SHA-256 verify, and atomically install portable Node LTS."""
    config_root = resolve_config_dir(base_dir)
    ensure_state_layout(config_root)
    runtime_parent = config_root / "runtime"
    runtime_parent.mkdir(parents=True, exist_ok=True, mode=0o700)

    os_name, arch_name, ext = _node_platform_arch()
    folder_name = f"node-v{version}-{os_name}-{arch_name}"
    filename = f"{folder_name}.{ext}"
    base = dist_base_url.rstrip("/")
    sums_url = f"{base}/v{version}/SHASUMS256.txt"
    tarball_url = f"{base}/v{version}/{filename}"

    sums_text = _download_bytes(sums_url).decode("utf-8", errors="replace")
    expected_sha = parse_sha256sums(sums_text, filename)
    if expected_sha is None:
        raise SnowError(
            "browser_node_checksum_missing",
            f"SHASUMS256.txt did not list {filename!r}.",
            next_steps=(
                "Retry 'snow browser setup' or install Node.js >= 20 manually.",
            ),
        )

    staging = Path(tempfile.mkdtemp(prefix=".node-install-", dir=str(runtime_parent)))
    target_dir = runtime_node_dir(base_dir)
    backup_dir: Path | None = None
    try:
        archive_path = staging / filename
        actual_sha = _download_to_file(tarball_url, archive_path)
        if actual_sha.lower() != expected_sha.lower():
            raise SnowError(
                "browser_node_checksum_mismatch",
                f"SHA-256 mismatch for {filename}: expected {expected_sha}, got {actual_sha}.",
                next_steps=("Retry 'snow browser setup' on a trusted network.",),
            )
        extract_dir = staging / "extracted"
        extract_dir.mkdir(mode=0o700)
        if ext == "zip":
            _safe_extract_zip(archive_path, extract_dir)
            node_bin = "node.exe"
        else:
            _safe_extract_tar(archive_path, extract_dir)
            node_bin = "bin/node"
        unpacked = extract_dir / folder_name
        if not (unpacked / node_bin).is_file():
            children = [p for p in extract_dir.iterdir() if p.is_dir()]
            if len(children) == 1 and (children[0] / node_bin).is_file():
                unpacked = children[0]
            else:
                raise SnowError(
                    "browser_node_extract_failed",
                    f"Extracted Node archive did not contain {node_bin} under {folder_name!r}.",
                )
        if target_dir.exists():
            backup_dir = Path(
                tempfile.mkdtemp(prefix=".node-backup-", dir=str(runtime_parent))
            )
            backup_dir.rmdir()
            os.replace(target_dir, backup_dir)
        os.replace(unpacked, target_dir)
        if backup_dir is not None and backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)
    except Exception:
        if backup_dir is not None and backup_dir.exists() and not target_dir.exists():
            os.replace(backup_dir, target_dir)
        raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    info = _probe_node_at("managed", managed_node_bin(base_dir))
    if info is None or not info.meets_requirement:
        raise SnowError(
            "browser_node_install_failed",
            f"Managed Node at {managed_node_bin(base_dir)} failed verification.",
            next_steps=("Install Node.js >= 20 manually and retry.",),
        )
    return info


# ---- Managed @playwright/cli & config -----------------------------------------


def install_managed_playwright_cli(
    node: NodeInfo,
    base_dir: str | Path | None = None,
    *,
    force: bool = False,
    timeout_s: float = 300.0,
) -> PlaywrightCliInfo:
    """Install ``@playwright/cli`` locally into ``<config_dir>/tools/playwright-cli/``."""
    config_root = resolve_config_dir(base_dir)
    ensure_state_layout(config_root)
    tool_dir = playwright_tool_dir(base_dir)
    tool_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    pkg_json = tool_dir / "package.json"
    if not pkg_json.is_file():
        _atomic_write_json(
            pkg_json,
            {"name": "snow-agent-playwright-cli", "private": True},
        )

    npm_bin = node.npm_path or shutil.which("npm")
    if not npm_bin:
        raise SnowError(
            "browser_npm_missing",
            "npm was not found alongside the detected Node.js runtime.",
            next_steps=(
                "Install Node.js >= 20 with npm, or run 'snow browser setup --force'.",
            ),
        )

    pkg_spec = "@playwright/cli@latest" if force else "@playwright/cli"
    argv = [npm_bin, "install", "--no-audit", "--no-fund", pkg_spec]
    if force:
        argv.append("--force")

    env = subprocess_env_for_node(node)
    try:
        proc = subprocess.run(
            argv,
            cwd=str(tool_dir),
            env=env,
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired as err:
        raise SnowError(
            "browser_cli_install_timeout",
            f"Installing @playwright/cli timed out after {int(timeout_s)}s.",
            next_steps=("Check network/npm registry access and retry 'snow browser setup'.",),
        ) from err
    except OSError as err:
        raise SnowError(
            "browser_cli_install_failed",
            f"Failed to invoke npm at {npm_bin}: {err}",
            next_steps=("Verify Node.js/npm installation and retry 'snow browser setup'.",),
        ) from err

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-600:]
        raise SnowError(
            "browser_cli_install_failed",
            f"npm install @playwright/cli exited with status {proc.returncode}.",
            next_steps=(
                "Check npm connectivity or proxy settings and retry 'snow browser setup'.",
            ),
            details={"stderr_tail": detail} if detail else {},
        )

    managed_bin = managed_playwright_cli_bin(base_dir)
    if not (managed_bin.is_file() and os.access(managed_bin, os.X_OK)):
        raise SnowError(
            "browser_cli_install_failed",
            f"@playwright/cli binary was not created at {managed_bin}.",
            next_steps=("Retry 'snow browser setup --force'.",),
        )

    version = _probe_binary_version(managed_bin, env=env)
    return PlaywrightCliInfo(source="managed", path=str(managed_bin), version=version)


def ensure_managed_cli_config(
    base_dir: str | Path | None = None,
    *,
    browsers: list[BrowserBinaryInfo] | None = None,
    force: bool = False,
) -> tuple[Path, str | None]:
    """Create or refresh ``<config_dir>/browser/cli.config.json``."""
    config_root = resolve_config_dir(base_dir)
    ensure_state_layout(config_root)
    config_path = managed_cli_config_path(base_dir)
    detected = detect_system_browsers() if browsers is None else browsers
    channel = preferred_browser_channel(detected)

    if config_path.is_file() and not force:
        existing_channel = read_config_channel(config_path)
        return config_path, existing_channel if existing_channel is not None else channel

    browser_section: dict[str, Any] = {"browserName": "chromium"}
    if channel is not None:
        browser_section["launchOptions"] = {"channel": channel}
    _atomic_write_json(config_path, {"browser": browser_section})
    return config_path, channel


def read_config_channel(config_path: Path) -> str | None:
    """Read ``browser.launchOptions.channel`` from a ``cli.config.json`` if present."""
    if not config_path.is_file():
        return None
    try:
        doc = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(doc, dict):
        return None
    browser = doc.get("browser")
    if not isinstance(browser, dict):
        return None
    launch = browser.get("launchOptions")
    if not isinstance(launch, dict):
        return None
    channel = launch.get("channel")
    return str(channel) if isinstance(channel, str) and channel else None


def install_playwright_browser(
    cli: PlaywrightCliInfo,
    node: NodeInfo,
    *,
    base_dir: str | Path | None = None,
    timeout_s: float = 600.0,
) -> dict[str, Any]:
    """Install Playwright's bundled Chromium via ``playwright-cli install-browser``."""
    if not cli.path:
        raise SnowError(
            "browser_cli_missing",
            "playwright-cli is not installed.",
            next_steps=("Run 'snow browser setup' first.",),
        )
    work_dir = browser_root_dir(base_dir)
    work_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    env = subprocess_env_for_node(node)
    try:
        proc = subprocess.run(
            [cli.path, "install-browser", "chromium"],
            cwd=str(work_dir),
            env=env,
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired as err:
        raise SnowError(
            "browser_install_timeout",
            f"Browser download timed out after {int(timeout_s)}s.",
            next_steps=("Retry 'snow browser setup --install-browser'.",),
        ) from err
    except OSError as err:
        raise SnowError(
            "browser_install_failed",
            f"Failed to run playwright-cli install-browser: {err}",
            next_steps=("Retry 'snow browser setup --install-browser'.",),
        ) from err
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-600:]
        raise SnowError(
            "browser_install_failed",
            f"playwright-cli install-browser exited with status {proc.returncode}.",
            next_steps=(
                "Install Google Chrome or retry 'snow browser setup --install-browser'.",
            ),
            details={"stderr_tail": detail} if detail else {},
        )
    return {
        "installed": True,
        "stdout": (proc.stdout or "").strip(),
    }


def setup_browser_runtime(
    *,
    base_dir: str | Path | None = None,
    install_node: bool = True,
    install_browser: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Ensure Node >= 20, managed ``@playwright/cli``, and default config exist."""
    actions: list[str] = []
    node = detect_node(base_dir)
    if not node.meets_requirement or (force and node.source == "managed"):
        if not install_node:
            version_hint = (
                f"Detected Node {node.version} (< {MIN_NODE_MAJOR})"
                if node.version
                else "No Node.js runtime found"
            )
            raise SnowError(
                "browser_node_required",
                f"{version_hint}; Node.js >= {MIN_NODE_MAJOR} is required"
                " and --no-install-node was set.",
                next_steps=(
                    "Run 'snow browser setup' without --no-install-node to install a"
                    " managed Node.js LTS runtime.",
                    f"Or install Node.js >= {MIN_NODE_MAJOR} on PATH and retry.",
                ),
            )
        node = install_managed_node(base_dir)
        actions.append(f"installed_managed_node:{node.version}")

    cli = detect_playwright_cli(base_dir, node=node)
    if cli.source == "missing" or force:
        cli = install_managed_playwright_cli(node, base_dir, force=force)
        actions.append(f"installed_playwright_cli:{cli.version or 'managed'}")

    browsers = detect_system_browsers()
    config_path, channel = ensure_managed_cli_config(
        base_dir, browsers=browsers, force=force
    )
    actions.append(f"ensured_config:{config_path}")

    browser_installed = False
    if install_browser or not browsers:
        install_playwright_browser(cli, node, base_dir=base_dir)
        browser_installed = True
        actions.append("installed_playwright_chromium")

    return {
        "node": node.to_dict(),
        "playwright_cli": cli.to_dict(),
        "system_browsers": [b.to_dict() for b in browsers],
        "preferred_channel": channel,
        "config_path": str(config_path),
        "browser_installed": browser_installed,
        "actions": actions,
    }


def ensure_runtime_ready(
    base_dir: str | Path | None = None,
) -> tuple[NodeInfo, PlaywrightCliInfo, Path, bool]:
    """Return ``(node, cli, config_path, bootstrapped)``, auto-bootstrapping lazily."""
    node = detect_node(base_dir)
    cli = (
        detect_playwright_cli(base_dir, node=node, probe_version=False)
        if node.meets_requirement
        else PlaywrightCliInfo(source="missing")
    )
    if node.meets_requirement and cli.source != "missing":
        config_path, _ = ensure_managed_cli_config(base_dir)
        return node, cli, config_path, False

    setup_browser_runtime(
        base_dir=base_dir,
        install_node=True,
        install_browser=False,
        force=False,
    )
    node = detect_node(base_dir)
    cli = detect_playwright_cli(base_dir, node=node, probe_version=False)
    config_path, _ = ensure_managed_cli_config(base_dir)
    if not node.meets_requirement or cli.source == "missing":
        raise SnowError(
            "browser_setup_incomplete",
            "Browser runtime bootstrap did not produce a runnable playwright-cli.",
            next_steps=("Run 'snow browser setup --force' to diagnose and repair.",),
        )
    return node, cli, config_path, True
