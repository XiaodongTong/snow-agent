"""Upgrade the running snow-agent install to the latest stable PyPI release.

The version check always uses the public PyPI JSON API. The install step
follows how this process was installed: pip in the current interpreter, pipx,
or ``uv tool``. Editable checkouts, local or VCS installs, and one-shot uvx
environments are not replaced.
"""

from __future__ import annotations

import importlib.metadata
import importlib.util
import json
import os
import re
import shutil
import site
import subprocess
import sys
import sysconfig
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import __version__
from .errors import SnowError
from .logutil import log_event

PACKAGE = "snow-agent"
PYPI_JSON_URL = "https://pypi.org/pypi/snow-agent/json"
CHECK_TIMEOUT_S = 20.0
UPGRADE_TIMEOUT_S = 180.0
_MAX_BODY = 2 * 1024 * 1024
_PYPI_HOSTS = frozenset({"pypi.org", "files.pythonhosted.org"})
_STABLE_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_URL_USERINFO_RE = re.compile(r"(https?://)[^/\s:@]+:[^/\s@]+@")
_OUTPUT_TAIL = 800


@dataclass(frozen=True)
class InstallEnv:
    """Facts about the install that is executing this process."""

    distribution_found: bool
    direct_url: dict[str, Any] | None
    prefix: str
    in_venv: bool
    externally_managed: bool
    user_site_install: bool
    uv_receipt: bool
    uv_cache: bool
    pipx_env: bool
    python: str
    pip_available: bool
    uv_bin: str
    pipx_bin: str


@dataclass(frozen=True)
class InstallInfo:
    """How, and whether, this process can be upgraded in place."""

    installer: str
    can_upgrade: bool
    command: tuple[str, ...]
    refusal_code: str
    refusal_template: str
    refusal_steps: tuple[str, ...]


def upgrade(*, check_only: bool = False, opener=None) -> dict[str, Any]:
    """Compare this process with PyPI and maybe upgrade it.

    ``opener`` replaces ``urllib.request.urlopen`` in tests. The installer
    subprocess is ``run_command`` so tests can replace that global.
    """
    current = __version__
    current_key = _version_key(current)
    info = inspect_install()
    latest = select_latest_version(fetch_pypi_payload(opener=opener))
    latest_key = _version_key(latest)
    newer = latest_key > current_key
    blocker = info.refusal_code if newer and not info.can_upgrade else None
    result: dict[str, Any] = {
        "version": current,
        "latest_version": latest,
        "installed_version": current,
        "update_available": newer,
        "updated": False,
        "installer": info.installer,
        "can_upgrade": info.can_upgrade,
        "blocker": blocker,
        "checked_only": check_only,
        "restart_required": False,
        "next_steps": _pending_steps(info, newer=newer, check_only=check_only),
    }
    if not newer or check_only:
        log_event(
            "upgrade",
            installer=info.installer,
            updated=False,
            checked_only=check_only,
            latest=latest,
        )
        return result
    if not info.can_upgrade:
        _log_failure(info, info.refusal_code)
        raise SnowError(
            info.refusal_code,
            info.refusal_template.format(version=current, latest=latest),
            next_steps=info.refusal_steps,
            details={
                "version": current,
                "latest_version": latest,
                "installer": info.installer,
            },
        )
    if not info.command:
        _log_failure(info, "upgrade_tool_missing")
        raise SnowError(
            "upgrade_tool_missing",
            f"No upgrade command is available for the {info.installer} install.",
            next_steps=("Reinstall snow-agent with pip, pipx, or uv tool.",),
            details={"installer": info.installer},
        )
    installed = _run_upgrade(info, current=current, latest=latest)
    installed_key = _version_key(installed)
    result["installed_version"] = installed
    result["updated"] = installed_key > current_key
    result["update_available"] = latest_key > installed_key
    result["restart_required"] = result["updated"]
    result["blocker"] = None
    result["next_steps"] = ["snow-agent --version"] if result["updated"] else []
    log_event(
        "upgrade",
        installer=info.installer,
        updated=result["updated"],
        checked_only=False,
        latest=latest,
    )
    return result


def inspect_install() -> InstallInfo:
    """Classify the install that is executing this process."""
    return classify_install(_live_env())


def classify_install(env: InstallEnv) -> InstallInfo:
    """Decide the upgrade command from install facts, without reading the OS."""
    if not env.distribution_found:
        return _refuse(
            "missing",
            "upgrade_not_installed",
            "snow-agent {version} is not installed as a package, so there is"
            " nothing to upgrade. PyPI latest is {latest}.",
            (
                "Install snow-agent with pip, pipx, or 'uv tool install snow-agent'.",
                "Then run 'snow-agent upgrade'.",
            ),
        )
    if _editable(env.direct_url):
        return _refuse(
            "editable",
            "upgrade_editable",
            "snow-agent {version} is an editable source checkout; PyPI {latest}"
            " was not installed over it.",
            (
                "Update this checkout from its source repository and reinstall"
                " the editable package.",
                "snow upgrade only replaces a non-editable pip, pipx, or uv tool install.",
            ),
        )
    if _unmanaged(env.direct_url):
        return _refuse(
            "unmanaged",
            "upgrade_unmanaged",
            "snow-agent {version} came from a local path or VCS URL, not a"
            " package index; PyPI {latest} was not installed over it.",
            (
                "Reinstall from the same local path or VCS URL to update this checkout.",
                "To use snow upgrade, reinstall snow-agent from PyPI with pip, pipx, or uv tool.",
            ),
        )
    parts = _path_parts(env.prefix)
    if env.uv_receipt or _has_uv_tool(parts):
        if env.uv_bin:
            return _ready("uv", (env.uv_bin, "tool", "upgrade", PACKAGE))
        return _refuse(
            "uv",
            "upgrade_tool_missing",
            "snow-agent {version} is a uv tool install, but 'uv' was not found"
            " on PATH. PyPI latest is {latest}.",
            ("Install uv, or run 'snow upgrade' from a shell where uv is on PATH.",),
        )
    if env.uv_cache or _has_uv_cache(parts):
        return _refuse(
            "ephemeral",
            "upgrade_ephemeral",
            "This process is a one-shot uvx or uv tool run of snow-agent"
            " {version}; it has no persistent install to replace. PyPI latest"
            " is {latest}.",
            (
                "Run 'uvx --refresh snow-agent' to start the latest release.",
                "Or install it persistently with 'uv tool install snow-agent',"
                " then run 'snow upgrade'.",
            ),
        )
    if env.pipx_env or _has_pipx(parts):
        if env.pipx_bin:
            return _ready("pipx", (env.pipx_bin, "upgrade", PACKAGE))
        return _refuse(
            "pipx",
            "upgrade_tool_missing",
            "snow-agent {version} is a pipx install, but 'pipx' was not found"
            " on PATH. PyPI latest is {latest}.",
            ("Install pipx, or run 'snow upgrade' from a shell where pipx is on PATH.",),
        )
    if not env.python or not env.pip_available:
        return _refuse(
            "pip",
            "upgrade_tool_missing",
            "snow-agent {version} is a pip install, but pip is not available"
            " in this interpreter. PyPI latest is {latest}.",
            ("Install pip for this Python, or reinstall snow-agent with pipx or uv tool.",),
        )
    return _ready("pip", _pip_command(env))


def fetch_pypi_payload(opener=None) -> dict[str, Any]:
    """Read the snow-agent project JSON from public PyPI."""
    open_fn = opener or urllib.request.urlopen
    request = urllib.request.Request(
        PYPI_JSON_URL,
        headers={
            "Accept": "application/json",
            "User-Agent": f"snow-agent/{__version__}",
        },
    )
    try:
        with open_fn(request, timeout=CHECK_TIMEOUT_S) as response:
            final = response.geturl()
            _require_pypi_url(final)
            body = response.read(_MAX_BODY + 1)
    except SnowError:
        raise
    except Exception as err:
        raise SnowError(
            "upgrade_check_failed",
            "Could not read the latest snow-agent release from PyPI.",
            next_steps=(
                "Check network access to https://pypi.org and retry 'snow-agent upgrade'.",
            ),
            details={"reason": type(err).__name__},
        ) from err
    if len(body) > _MAX_BODY:
        raise SnowError(
            "upgrade_check_failed",
            "The PyPI version response was larger than expected.",
            next_steps=("Retry 'snow-agent upgrade'.",),
        )
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as err:
        raise SnowError(
            "upgrade_check_failed",
            "PyPI did not return JSON for the snow-agent project.",
            next_steps=("Retry 'snow-agent upgrade'.",),
            details={"reason": type(err).__name__},
        ) from err
    if not isinstance(payload, dict):
        raise SnowError(
            "upgrade_check_failed",
            "PyPI did not return a JSON object for the snow-agent project.",
            next_steps=("Retry 'snow-agent upgrade'.",),
        )
    return payload


def select_latest_version(payload: dict[str, Any]) -> str:
    """Highest installable X.Y.Z release, skipping pre-releases and yanked files."""
    releases = payload.get("releases")
    if not isinstance(releases, dict):
        raise SnowError(
            "upgrade_check_failed",
            "PyPI did not list releases of snow-agent.",
            next_steps=("Retry 'snow-agent upgrade' later.",),
        )
    best: tuple[int, int, int] | None = None
    best_name = ""
    for name, files in releases.items():
        if not isinstance(name, str):
            continue
        match = _STABLE_RE.fullmatch(name)
        if match is None or not _installable(files):
            continue
        key = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
        if best is None or key > best:
            best = key
            best_name = name
    if not best_name:
        raise SnowError(
            "upgrade_check_failed",
            "PyPI did not list an installable stable release of snow-agent.",
            next_steps=("Retry 'snow-agent upgrade' later.",),
        )
    return best_name


def run_command(argv: list[str]) -> subprocess.CompletedProcess[str]:
    """Run an upgrade or version-probe command without a shell."""
    return subprocess.run(
        argv,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=UPGRADE_TIMEOUT_S,
        check=False,
    )


def scrub_text(text: str) -> str:
    """Drop userinfo from URLs so index credentials cannot reach the output."""
    return _URL_USERINFO_RE.sub(r"\1", text or "")


def _run_upgrade(info: InstallInfo, *, current: str, latest: str) -> str:
    completed = _invoke(list(info.command))
    output = _combined_output(completed)
    if completed.returncode != 0:
        if _pip_module_missing(info, output):
            _log_failure(info, "upgrade_tool_missing")
            raise SnowError(
                "upgrade_tool_missing",
                f"snow-agent {current} is a pip install, but this interpreter"
                f" cannot run pip. PyPI latest is {latest}.",
                next_steps=(
                    "Install pip for this Python, or reinstall snow-agent with pipx or uv tool.",
                ),
                details=_failure_details(info, current, latest, completed.returncode, output),
            )
        _log_failure(info, "upgrade_failed")
        raise SnowError(
            "upgrade_failed",
            f"The {info.installer} upgrade command exited {completed.returncode}.",
            next_steps=("Retry 'snow-agent upgrade' after the package index is reachable.",),
            details=_failure_details(info, current, latest, completed.returncode, output),
        )
    probed = _invoke(_version_probe_argv())
    probe_output = _combined_output(probed)
    installed = _parse_probe(probed.stdout) if probed.returncode == 0 else None
    if installed is None:
        _log_failure(info, "upgrade_failed")
        raise SnowError(
            "upgrade_failed",
            f"The {info.installer} upgrade command finished, but the installed"
            " version could not be read.",
            next_steps=("Run 'snow-agent --version' in a new shell.",),
            details=_failure_details(info, current, latest, probed.returncode, probe_output),
        )
    if _version_key(installed) <= _version_key(current):
        _log_failure(info, "upgrade_failed")
        raise SnowError(
            "upgrade_failed",
            f"The {info.installer} upgrade command finished, but snow-agent is"
            f" still {installed} (latest on PyPI is {latest}).",
            next_steps=(
                "Check the active package index and any version constraints,"
                " then retry 'snow-agent upgrade'.",
                "Run 'snow-agent --version' in a new shell to see what is installed.",
            ),
            details=_failure_details(info, current, latest, completed.returncode, output),
        )
    return installed


def _invoke(argv: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return run_command(argv)
    except subprocess.TimeoutExpired as err:
        raise SnowError(
            "upgrade_failed",
            "The upgrade command timed out.",
            next_steps=("Retry 'snow-agent upgrade' when the package index is reachable.",),
        ) from err
    except FileNotFoundError as err:
        raise SnowError(
            "upgrade_tool_missing",
            "The upgrade command could not be started.",
            next_steps=("Install the tool that manages this snow-agent install and retry.",),
        ) from err
    except OSError as err:
        raise SnowError(
            "upgrade_failed",
            f"The upgrade command could not be started ({type(err).__name__}).",
            next_steps=("Retry 'snow-agent upgrade'.",),
            details={"reason": type(err).__name__},
        ) from err


def _version_probe_argv() -> list[str]:
    python = sys.executable or "python3"
    return [
        python,
        "-c",
        "import importlib.metadata as m; print(m.version('snow-agent'))",
    ]


def _parse_probe(stdout: str) -> str | None:
    for line in reversed((stdout or "").splitlines()):
        candidate = line.strip()
        if _STABLE_RE.fullmatch(candidate):
            return candidate
    return None


def _pending_steps(info: InstallInfo, *, newer: bool, check_only: bool) -> list[str]:
    if not newer:
        return []
    if info.can_upgrade and check_only:
        return ["snow-agent upgrade"]
    if not info.can_upgrade:
        return list(info.refusal_steps)
    return []


def _failure_details(
    info: InstallInfo,
    current: str,
    latest: str,
    exit_code: int,
    output: str,
) -> dict[str, Any]:
    details: dict[str, Any] = {
        "version": current,
        "latest_version": latest,
        "installer": info.installer,
        "exit_code": exit_code,
    }
    tail = _tail(output)
    if tail:
        details["output"] = tail
    return details


def _combined_output(proc: subprocess.CompletedProcess[str]) -> str:
    return scrub_text(f"{proc.stdout or ''}\n{proc.stderr or ''}")


def _tail(text: str) -> str:
    cleaned = scrub_text(text).strip()
    if len(cleaned) <= _OUTPUT_TAIL:
        return cleaned
    return cleaned[-_OUTPUT_TAIL:]


def _pip_module_missing(info: InstallInfo, output: str) -> bool:
    return info.installer == "pip" and "No module named pip" in output


def _log_failure(info: InstallInfo, code: str) -> None:
    log_event("upgrade", installer=info.installer, result="failed", code=code)


def _version_key(text: str) -> tuple[int, int, int]:
    match = _STABLE_RE.fullmatch(text.strip())
    if match is None:
        raise SnowError(
            "upgrade_version_unsupported",
            f"Version {text!r} is not an X.Y.Z release, so it cannot be compared with PyPI.",
            next_steps=("Install a stable snow-agent release, then run 'snow-agent upgrade'.",),
        )
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _installable(files: object) -> bool:
    if not isinstance(files, list) or not files:
        return False
    for item in files:
        if isinstance(item, dict) and not item.get("yanked"):
            return True
    return False


def _editable(direct: dict[str, Any] | None) -> bool:
    if not direct:
        return False
    dir_info = direct.get("dir_info")
    return isinstance(dir_info, dict) and dir_info.get("editable") is True


def _unmanaged(direct: dict[str, Any] | None) -> bool:
    if not direct:
        return False
    if direct.get("vcs_info") or isinstance(direct.get("dir_info"), dict):
        return True
    url = str(direct.get("url") or "")
    return urllib.parse.urlparse(url).scheme == "file"


def _ready(installer: str, command: tuple[str, ...]) -> InstallInfo:
    return InstallInfo(
        installer=installer,
        can_upgrade=True,
        command=command,
        refusal_code="",
        refusal_template="",
        refusal_steps=(),
    )


def _refuse(
    installer: str,
    code: str,
    template: str,
    steps: tuple[str, ...],
) -> InstallInfo:
    return InstallInfo(
        installer=installer,
        can_upgrade=False,
        command=(),
        refusal_code=code,
        refusal_template=template,
        refusal_steps=steps,
    )


def _pip_command(env: InstallEnv) -> tuple[str, ...]:
    command = [
        env.python,
        "-m",
        "pip",
        "install",
        "--upgrade",
        "--disable-pip-version-check",
    ]
    if env.user_site_install and not env.in_venv:
        command.append("--user")
    if env.externally_managed and not env.in_venv:
        command.append("--break-system-packages")
    command.append(PACKAGE)
    return tuple(command)


def _path_parts(prefix: str) -> list[str]:
    return [part.lower() for part in prefix.replace("\\", "/").split("/") if part]


def _has_uv_tool(parts: list[str]) -> bool:
    for index in range(len(parts) - 1):
        if parts[index] == "uv" and parts[index + 1] == "tools":
            return True
    return False


def _has_uv_cache(parts: list[str]) -> bool:
    for index, part in enumerate(parts):
        if part != "uv":
            continue
        rest = parts[index + 1 :]
        if not rest:
            continue
        if rest[0].startswith("environments") or rest[0].startswith("archive"):
            return True
        if rest[0] == "cache" and any(
            item.startswith("environments") or item.startswith("archive") for item in rest[1:]
        ):
            return True
    return False


def _has_pipx(parts: list[str]) -> bool:
    for index in range(len(parts) - 1):
        if parts[index] == "pipx" and parts[index + 1] in {"venvs", "shared"}:
            return True
    return False


def _require_pypi_url(url: str) -> None:
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host not in _PYPI_HOSTS:
        raise SnowError(
            "upgrade_check_failed",
            "The PyPI version check was redirected away from pypi.org.",
            next_steps=(
                "Retry 'snow-agent upgrade' on a network that reaches https://pypi.org.",
            ),
        )


def _live_env() -> InstallEnv:
    dist = _distribution()
    prefix = Path(sys.prefix)
    return InstallEnv(
        distribution_found=dist is not None,
        direct_url=_direct_url(dist),
        prefix=str(prefix),
        in_venv=sys.prefix != sys.base_prefix,
        externally_managed=_externally_managed(),
        user_site_install=_user_site_install(dist),
        uv_receipt=(prefix / "uv-receipt.toml").is_file(),
        uv_cache=_under(prefix, os.environ.get("UV_CACHE_DIR")),
        pipx_env=_under(prefix, os.environ.get("PIPX_HOME")),
        python=sys.executable or "",
        pip_available=importlib.util.find_spec("pip") is not None,
        uv_bin=shutil.which("uv") or "",
        pipx_bin=shutil.which("pipx") or "",
    )


def _distribution():
    try:
        return importlib.metadata.distribution(PACKAGE)
    except importlib.metadata.PackageNotFoundError:
        return None


def _direct_url(dist) -> dict[str, Any] | None:
    if dist is None:
        return None
    raw = dist.read_text("direct_url.json")
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {"url": "file://invalid-direct-url"}
    if not isinstance(parsed, dict):
        return {"url": "file://invalid-direct-url"}
    return parsed


def _user_site_install(dist) -> bool:
    if dist is None or sys.prefix != sys.base_prefix:
        return False
    try:
        user_site = site.getusersitepackages()
    except Exception:
        return False
    if not isinstance(user_site, str) or not user_site:
        return False
    try:
        user_root = Path(user_site).resolve()
        location = Path(str(dist.locate_file(""))).resolve()
    except OSError:
        return False
    return location == user_root or user_root in location.parents


def _externally_managed() -> bool:
    if sys.prefix != sys.base_prefix:
        return False
    stdlib = Path(sysconfig.get_path("stdlib"))
    return (stdlib / "EXTERNALLY-MANAGED").is_file()


def _under(prefix: Path, root: str | None) -> bool:
    if not root:
        return False
    try:
        prefix.resolve().relative_to(Path(root).expanduser().resolve())
    except (OSError, ValueError):
        return False
    return True
