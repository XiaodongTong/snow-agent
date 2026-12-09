"""Tests for ``snow upgrade``: version selection, install kind, and the CLI."""

from __future__ import annotations

import base64
import json
import os
import socket
import ssl
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import truststore

from snow_agent import __version__
from snow_agent.cli.app import run_cli
from snow_agent.core import services, upgrade_tls
from snow_agent.core import upgrade as upgrade_mod
from snow_agent.core.errors import SnowError
from snow_agent.core.upgrade import (
    PYPI_JSON_URL,
    InstallEnv,
    classify_install,
    fetch_pypi_payload,
    inspect_install,
    scrub_text,
    select_latest_version,
)

INSTALLERS = {"pip", "pipx", "uv", "ephemeral", "editable", "unmanaged", "missing"}


def bump(version: str) -> str:
    major, minor, patch = (int(part) for part in version.split("."))
    return f"{major}.{minor}.{patch + 1}"


def make_env(**overrides: object) -> InstallEnv:
    values: dict[str, object] = {
        "distribution_found": True,
        "direct_url": None,
        "prefix": "/opt/venv/snow",
        "in_venv": True,
        "externally_managed": False,
        "user_site_install": False,
        "uv_receipt": False,
        "uv_pinned": False,
        "uv_cache": False,
        "pipx_env": False,
        "python": "/usr/bin/python3",
        "pip_available": True,
        "uv_bin": "",
        "pipx_bin": "",
    }
    values.update(overrides)
    return InstallEnv(**values)  # type: ignore[arg-type]


def releases(*versions: str, yanked: set[str] | None = None) -> dict:
    yanked = yanked or set()
    body = {}
    for version in versions:
        body[version] = [
            {
                "packagetype": "bdist_wheel",
                "yanked": version in yanked,
                "filename": f"snow_agent-{version}.whl",
            }
        ]
    return {"releases": body}


class _Response:
    def __init__(self, body: bytes, url: str = PYPI_JSON_URL) -> None:
        self._body = body
        self._url = url

    def geturl(self) -> str:
        return self._url

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            return self._body
        return self._body[:n]

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *args: object) -> bool:
        return False


def opener_for(payload: dict, url: str = PYPI_JSON_URL):
    raw = json.dumps(payload).encode()

    def open(request, timeout: float = 0):
        assert request.get_full_url() == PYPI_JSON_URL
        assert timeout == upgrade_mod.CHECK_TIMEOUT_S
        return _Response(raw, url)

    return open


class Runner:
    def __init__(self, installed: str) -> None:
        self.calls: list[list[str]] = []
        self.install_code = 0
        self.install_stderr = ""
        self.probe_code = 0
        self.probe_stdout = installed + "\n"

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        if len(argv) >= 2 and argv[1] == "-c":
            return subprocess.CompletedProcess(argv, self.probe_code, self.probe_stdout, "")
        return subprocess.CompletedProcess(argv, self.install_code, "", self.install_stderr)


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(tmp_path / "config"))
    return tmp_path / "config"


def cli(capsys, *args: str) -> tuple[int, str, str]:
    code = run_cli(list(args))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def json_out(capsys, *args: str) -> tuple[int, dict]:
    code, out, _ = cli(capsys, *args)
    return code, json.loads(out)


def pip_info() -> upgrade_mod.InstallInfo:
    return classify_install(make_env())


def patch_upgrade(monkeypatch, info, payload, runner: Runner | None = None) -> Runner:
    active = runner or Runner(payload["releases"] and bump(__version__))
    monkeypatch.setattr(upgrade_mod, "inspect_install", lambda: info)
    monkeypatch.setattr(upgrade_mod, "fetch_pypi_payload", lambda opener=None: payload)
    monkeypatch.setattr(upgrade_mod, "run_command", active)
    return active


# ---- version selection -------------------------------------------------------


def test_select_latest_skips_prereleases_and_yanked_releases() -> None:
    payload = releases(
        "1.2.3",
        "1.2.4",
        "1.2.5rc1",
        "1.2.5a1",
        "1.3.0.dev1",
        "1.10.0",
        "2.0.0",
        yanked={"2.0.0"},
    )
    assert select_latest_version(payload) == "1.10.0"


def test_select_latest_keeps_a_release_that_still_has_a_file() -> None:
    payload = {
        "releases": {
            "1.0.0": [
                {"yanked": True, "packagetype": "bdist_wheel"},
                {"yanked": False, "packagetype": "sdist"},
            ]
        }
    }
    assert select_latest_version(payload) == "1.0.0"


def test_select_latest_rejects_an_empty_project() -> None:
    with pytest.raises(SnowError) as caught:
        select_latest_version({"releases": {}})
    assert caught.value.code == "upgrade_check_failed"


def test_fetch_rejects_a_redirect_away_from_pypi() -> None:
    def open(request, timeout: float = 0):
        return _Response(b"{}", "http://evil.example/json")

    with pytest.raises(SnowError) as caught:
        fetch_pypi_payload(opener=open)
    assert caught.value.code == "upgrade_check_failed"
    assert "redirected" in caught.value.message


def test_fetch_rejects_non_json() -> None:
    def open(request, timeout: float = 0):
        return _Response(b"nope")

    with pytest.raises(SnowError) as caught:
        fetch_pypi_payload(opener=open)
    assert caught.value.code == "upgrade_check_failed"
    assert "Expecting value" in caught.value.details["reason"]


def test_fetch_rejects_an_oversized_body() -> None:
    def open(request, timeout: float = 0):
        return _Response(b"x" * (upgrade_mod._MAX_BODY + 1))

    with pytest.raises(SnowError) as caught:
        fetch_pypi_payload(opener=open)
    assert caught.value.code == "upgrade_check_failed"


def test_network_failure_does_not_echo_url_credentials() -> None:
    def open(request, timeout: float = 0):
        raise urllib.error.URLError("https://user:SECRETTOKEN@example.com/simple")

    with pytest.raises(SnowError) as caught:
        upgrade_mod.upgrade(opener=open)
    rendered = json.dumps(caught.value.to_dict())
    assert caught.value.code == "upgrade_check_failed"
    assert "SECRETTOKEN" not in rendered
    assert caught.value.details["reason"] == "https://example.com/simple"
    assert "URLError" not in caught.value.details["reason"]


def test_unsupported_running_version_does_not_contact_pypi(monkeypatch) -> None:
    def boom(opener=None):
        raise AssertionError("version check should not run")

    monkeypatch.setattr(upgrade_mod, "__version__", "0.2.5.dev1")
    monkeypatch.setattr(upgrade_mod, "fetch_pypi_payload", boom)
    with pytest.raises(SnowError) as caught:
        upgrade_mod.upgrade()
    assert caught.value.code == "upgrade_version_unsupported"


def test_scrub_text_drops_url_userinfo() -> None:
    cleaned = scrub_text("see https://user:SECRETTOKEN@pypi.org/simple")
    assert cleaned == "see https://pypi.org/simple"
    assert scrub_text("socks5://user:SECRETTOKEN@127.0.0.1:1") == "socks5://127.0.0.1:1"


# ---- install kind ------------------------------------------------------------


def test_classify_pip_pipx_uv_and_refusals() -> None:
    pip = classify_install(make_env())
    assert pip.can_upgrade is True
    assert pip.command == (
        "/usr/bin/python3",
        "-m",
        "pip",
        "install",
        "--upgrade",
        "--disable-pip-version-check",
        "snow-agent",
    )

    user = classify_install(
        make_env(
            prefix="/usr",
            in_venv=False,
            user_site_install=True,
            externally_managed=True,
        )
    )
    assert user.command[-3:] == ("--user", "--break-system-packages", "snow-agent")

    managed_venv = classify_install(
        make_env(in_venv=True, externally_managed=True, user_site_install=True)
    )
    assert "--user" not in managed_venv.command
    assert "--break-system-packages" not in managed_venv.command

    pipx = classify_install(
        make_env(
            prefix="/home/u/.local/share/pipx/venvs/snow-agent",
            pipx_bin="/usr/bin/pipx",
        )
    )
    assert pipx.command == ("/usr/bin/pipx", "upgrade", "snow-agent")

    windows_pipx = classify_install(
        make_env(
            prefix=r"C:\Users\u\pipx\venvs\snow-agent",
            pipx_bin=r"C:\pipx.exe",
        )
    )
    assert windows_pipx.installer == "pipx"
    assert windows_pipx.command[-1] == "snow-agent"

    missing_pipx = classify_install(make_env(prefix="/home/u/.local/pipx/venvs/snow-agent"))
    assert missing_pipx.installer == "pipx"
    assert missing_pipx.refusal_code == "upgrade_tool_missing"

    uv = classify_install(
        make_env(
            prefix="/home/u/.local/share/uv/tools/snow-agent",
            uv_receipt=True,
            uv_bin="/usr/bin/uv",
        )
    )
    assert uv.command == (
        "/usr/bin/uv",
        "tool",
        "upgrade",
        "--reinstall-package",
        "snow-agent",
        "snow-agent",
    )

    uv_by_path = classify_install(
        make_env(prefix="/opt/uv/tools/snow-agent", uv_bin="/usr/bin/uv")
    )
    assert uv_by_path.installer == "uv"

    # uv tool upgrade exits 0 without installing anything for an exact pin.
    pinned_uv = classify_install(
        make_env(
            prefix="/home/u/.local/share/uv/tools/snow-agent",
            uv_receipt=True,
            uv_pinned=True,
            uv_bin="/usr/bin/uv",
        )
    )
    assert pinned_uv.installer == "uv"
    assert pinned_uv.can_upgrade is True
    assert pinned_uv.command == (
        "/usr/bin/uv",
        "tool",
        "install",
        "--reinstall-package",
        "snow-agent",
        "snow-agent@latest",
    )
    assert all(" " not in part for part in pinned_uv.command)

    ephemeral = classify_install(
        make_env(prefix="/home/u/.cache/uv/environments-v2/snow-agent-hash")
    )
    assert ephemeral.installer == "ephemeral"
    assert ephemeral.refusal_code == "upgrade_ephemeral"

    archive = classify_install(make_env(prefix="/home/u/.cache/uv/archive-v0/abc"))
    assert archive.installer == "ephemeral"
    windows_cache = classify_install(
        make_env(prefix=r"C:\Users\u\AppData\Local\uv\cache\environments-v2\snow")
    )
    assert windows_cache.installer == "ephemeral"
    assert classify_install(make_env(prefix="/custom/env", uv_cache=True)).installer == "ephemeral"

    receipt_wins = classify_install(
        make_env(
            prefix="/home/u/.cache/uv/environments-v2/snow-agent",
            uv_receipt=True,
            uv_bin="/usr/bin/uv",
        )
    )
    assert receipt_wins.installer == "uv"

    editable = classify_install(
        make_env(direct_url={"url": "file:///src", "dir_info": {"editable": True}})
    )
    assert editable.installer == "editable"
    assert editable.refusal_code == "upgrade_editable"

    local = classify_install(
        make_env(direct_url={"url": "file:///tmp/snow.whl", "archive_info": {}})
    )
    assert local.installer == "unmanaged"
    vcs = classify_install(
        make_env(direct_url={"url": "https://github.com/x/y", "vcs_info": {"vcs": "git"}})
    )
    assert vcs.installer == "unmanaged"
    mirror = classify_install(make_env(direct_url={"url": "https://mirror.example/snow.whl"}))
    assert mirror.installer == "pip" and mirror.can_upgrade is True

    missing = classify_install(make_env(distribution_found=False))
    assert missing.installer == "missing"
    assert missing.refusal_code == "upgrade_not_installed"
    no_pip = classify_install(make_env(pip_available=False))
    assert no_pip.refusal_code == "upgrade_tool_missing"
    custom_pipx = classify_install(
        make_env(prefix="/custom/snow", pipx_env=True, pipx_bin="/bin/pipx")
    )
    assert custom_pipx.command == ("/bin/pipx", "upgrade", "snow-agent")

    for info in (pip, user, pipx, uv, mirror, custom_pipx):
        assert info.command[-1] == "snow-agent"
        assert all(" " not in part for part in info.command)


def test_invalid_direct_url_is_not_treated_as_a_pypi_install(monkeypatch) -> None:
    class Dist:
        def read_text(self, name: str) -> str:
            return "not-json"

    monkeypatch.setattr(upgrade_mod, "_distribution", lambda: Dist())
    monkeypatch.setattr(upgrade_mod, "_user_site_install", lambda dist: False)
    info = inspect_install()
    assert info.installer == "unmanaged"
    assert info.can_upgrade is False


def test_inspect_install_reports_a_known_kind() -> None:
    info = inspect_install()
    assert info.installer in INSTALLERS
    assert isinstance(info.can_upgrade, bool)


# The two receipt shapes uv 0.11 writes for `uv tool install snow-agent==X.Y.Z`
# and for the `snow-agent@latest` reinstall that replaces it.
PINNED_RECEIPT = """\
[tool]
requirements = [{ name = "snow-agent", specifier = "==0.3.4" }]
entrypoints = [
    { name = "snow", install-path = "/home/u/.local/bin/snow", from = "snow-agent" },
    { name = "snow-agent", install-path = "/home/u/.local/bin/snow-agent", from = "snow-agent" },
]

[tool.options]
index-url = "https://pypi.org/simple"
"""
UNPINNED_RECEIPT = """\
[tool]
requirements = [{ name = "snow-agent" }]
entrypoints = [
    { name = "snow", install-path = "/home/u/.local/bin/snow", from = "snow-agent" },
]
"""


def test_uv_pin_is_read_from_the_receipt(tmp_path: Path) -> None:
    receipt = tmp_path / "uv-receipt.toml"

    receipt.write_text(PINNED_RECEIPT)
    assert upgrade_mod._uv_pinned(receipt) is True

    receipt.write_text(UNPINNED_RECEIPT)
    assert upgrade_mod._uv_pinned(receipt) is False

    # A pin on a `--with` package does not pin snow-agent.
    receipt.write_text(
        '[tool]\nrequirements = [{ name = "httpie", specifier = "==3.2.4" },'
        ' { name = "snow-agent" }]\n'
    )
    assert upgrade_mod._uv_pinned(receipt) is False

    receipt.write_text("[tool]\nrequirements = [{ name = ")
    assert upgrade_mod._uv_pinned(receipt) is False
    assert upgrade_mod._uv_pinned(tmp_path / "missing.toml") is False


def test_run_command_does_not_use_a_shell(monkeypatch) -> None:
    seen: dict[str, object] = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        seen["kwargs"] = kwargs
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(upgrade_mod.subprocess, "run", fake_run)
    upgrade_mod.run_command(["/usr/bin/python3", "-m", "pip", "install", "snow-agent"])
    assert seen["argv"] == ["/usr/bin/python3", "-m", "pip", "install", "snow-agent"]
    kwargs = seen["kwargs"]
    assert isinstance(kwargs, dict)
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs.get("shell") is not True


# ---- upgrade flow ------------------------------------------------------------


def test_check_reports_an_update_without_installing(monkeypatch) -> None:
    latest = bump(__version__)
    runner = patch_upgrade(monkeypatch, pip_info(), releases(__version__, latest))
    result = upgrade_mod.upgrade(check_only=True)
    assert result["update_available"] is True
    assert result["updated"] is False
    assert result["checked_only"] is True
    assert result["can_upgrade"] is True
    assert result["blocker"] is None
    assert result["next_steps"] == ["snow-agent upgrade"]
    assert runner.calls == []


def test_upgrade_installs_with_pip_and_reads_the_new_version(monkeypatch) -> None:
    latest = bump(__version__)
    events: list[tuple] = []
    runner = patch_upgrade(monkeypatch, pip_info(), releases(__version__, latest), Runner(latest))
    monkeypatch.setattr(
        upgrade_mod,
        "log_event",
        lambda *args, **kwargs: events.append((args, kwargs)),
    )
    result = upgrade_mod.upgrade()
    assert result["updated"] is True
    assert result["installed_version"] == latest
    assert result["restart_required"] is True
    assert result["update_available"] is False
    assert result["next_steps"] == ["snow-agent --version"]
    assert runner.calls[0][-1] == "snow-agent"
    assert runner.calls[0][1:3] == ["-m", "pip"]
    assert "--user" not in runner.calls[0]
    assert runner.calls[1][1] == "-c"
    assert all("SECRETTOKEN" not in json.dumps(event) for event in events)


def test_pinned_uv_install_is_reinstalled_with_latest(monkeypatch) -> None:
    latest = bump(__version__)
    info = classify_install(make_env(uv_receipt=True, uv_pinned=True, uv_bin="/usr/bin/uv"))
    runner = patch_upgrade(monkeypatch, info, releases(__version__, latest), Runner(latest))
    result = upgrade_mod.upgrade()
    assert result["updated"] is True
    assert result["installed_version"] == latest
    assert result["installer"] == "uv"
    assert runner.calls[0] == [
        "/usr/bin/uv",
        "tool",
        "install",
        "--reinstall-package",
        "snow-agent",
        "snow-agent@latest",
    ]
    assert runner.calls[1][1] == "-c"


def test_already_latest_does_not_run_the_installer(monkeypatch) -> None:
    runner = patch_upgrade(monkeypatch, pip_info(), releases("0.0.1", __version__))
    result = upgrade_mod.upgrade()
    assert result["updated"] is False
    assert result["update_available"] is False
    assert result["installed_version"] == __version__
    assert runner.calls == []


def test_editable_check_reports_the_blocker_without_failing(monkeypatch) -> None:
    latest = bump(__version__)
    info = classify_install(
        make_env(direct_url={"url": "file:///src", "dir_info": {"editable": True}})
    )
    runner = patch_upgrade(monkeypatch, info, releases(__version__, latest))
    result = upgrade_mod.upgrade(check_only=True)
    assert result["blocker"] == "upgrade_editable"
    assert result["can_upgrade"] is False
    assert result["update_available"] is True
    assert runner.calls == []


def test_editable_upgrade_refuses_to_replace_the_checkout(monkeypatch) -> None:
    latest = bump(__version__)
    info = classify_install(
        make_env(direct_url={"url": "file:///src", "dir_info": {"editable": True}})
    )
    runner = patch_upgrade(monkeypatch, info, releases(__version__, latest))
    with pytest.raises(SnowError) as caught:
        upgrade_mod.upgrade()
    assert caught.value.code == "upgrade_editable"
    assert latest in caught.value.message
    assert runner.calls == []


def test_ephemeral_upgrade_refuses_when_a_newer_release_exists(monkeypatch) -> None:
    latest = bump(__version__)
    info = classify_install(make_env(prefix="/home/u/.cache/uv/archive-v0/abc"))
    runner = patch_upgrade(monkeypatch, info, releases(__version__, latest))
    with pytest.raises(SnowError) as caught:
        upgrade_mod.upgrade()
    assert caught.value.code == "upgrade_ephemeral"
    assert any("uvx --refresh" in step for step in caught.value.next_steps)
    assert runner.calls == []


def test_installer_failure_scrubs_credentials(monkeypatch) -> None:
    latest = bump(__version__)
    runner = patch_upgrade(monkeypatch, pip_info(), releases(__version__, latest), Runner(latest))
    runner.install_code = 1
    runner.install_stderr = "https://user:SECRETTOKEN@example.com/simple\nERROR"
    with pytest.raises(SnowError) as caught:
        upgrade_mod.upgrade()
    rendered = json.dumps(caught.value.to_dict())
    assert caught.value.code == "upgrade_failed"
    assert "SECRETTOKEN" not in rendered
    assert "example.com/simple" in caught.value.details["output"]
    assert len(runner.calls) == 1


def test_missing_pip_module_is_tool_missing(monkeypatch) -> None:
    latest = bump(__version__)
    runner = patch_upgrade(monkeypatch, pip_info(), releases(__version__, latest), Runner(latest))
    runner.install_code = 1
    runner.install_stderr = "/usr/bin/python3: No module named pip"
    with pytest.raises(SnowError) as caught:
        upgrade_mod.upgrade()
    assert caught.value.code == "upgrade_tool_missing"


def test_unchanged_version_is_a_failure(monkeypatch) -> None:
    latest = bump(__version__)
    patch_upgrade(
        monkeypatch, pip_info(), releases(__version__, latest), Runner(__version__)
    )
    with pytest.raises(SnowError) as caught:
        upgrade_mod.upgrade()
    assert caught.value.code == "upgrade_failed"
    assert "still" in caught.value.message


def test_unreadable_installed_version_is_a_failure(monkeypatch) -> None:
    latest = bump(__version__)
    runner = patch_upgrade(monkeypatch, pip_info(), releases(__version__, latest), Runner(latest))
    runner.probe_code = 1
    runner.probe_stdout = ""
    with pytest.raises(SnowError) as caught:
        upgrade_mod.upgrade()
    assert caught.value.code == "upgrade_failed"
    assert "could not be read" in caught.value.message


def test_installer_timeout_is_a_failure(monkeypatch) -> None:
    latest = bump(__version__)
    patch_upgrade(monkeypatch, pip_info(), releases(__version__, latest))

    def timeout(argv):
        raise subprocess.TimeoutExpired(argv, 1)

    monkeypatch.setattr(upgrade_mod, "run_command", timeout)
    with pytest.raises(SnowError) as caught:
        upgrade_mod.upgrade()
    assert caught.value.code == "upgrade_failed"
    assert "timed out" in caught.value.message


def test_missing_installer_binary_is_tool_missing(monkeypatch) -> None:
    latest = bump(__version__)
    patch_upgrade(monkeypatch, pip_info(), releases(__version__, latest))

    def missing(argv):
        raise FileNotFoundError(argv[0])

    monkeypatch.setattr(upgrade_mod, "run_command", missing)
    with pytest.raises(SnowError) as caught:
        upgrade_mod.upgrade()
    assert caught.value.code == "upgrade_tool_missing"


# ---- CLI ---------------------------------------------------------------------


def test_upgrade_help_is_offline(capsys, monkeypatch) -> None:
    def boom(*args, **kwargs):
        raise AssertionError("help must not upgrade")

    monkeypatch.setattr(upgrade_mod, "fetch_pypi_payload", boom)
    monkeypatch.setattr(upgrade_mod, "run_command", boom)
    code, out, _ = cli(capsys, "upgrade", "--help")
    assert code == 0
    assert "--check" in out
    assert "upgrade_ephemeral" in out
    assert "snow-agent upgrade --check" in out
    code, payload = json_out(capsys, "help", "upgrade", "--format", "json")
    assert code == 0
    assert payload["path"] == ["upgrade"]
    assert payload["status"] == "available"
    assert any(item["code"] == "upgrade_editable" for item in payload["errors"])


def test_root_help_lists_upgrade(capsys) -> None:
    code, out, _ = cli(capsys, "--help")
    assert code == 0
    assert any(line.startswith("  upgrade") for line in out.splitlines())


def test_cli_check_and_upgrade_json(capsys, config: Path, monkeypatch) -> None:
    latest = bump(__version__)
    runner = patch_upgrade(
        monkeypatch, pip_info(), releases(__version__, latest), Runner(latest)
    )
    code, payload = json_out(capsys, "upgrade", "--check", "--json")
    assert code == 0
    assert payload["ok"] is True
    assert payload["update_available"] is True
    assert payload["updated"] is False
    assert payload["daemon_running"] is False
    assert payload["installer"] == "pip"
    assert set(payload) == {
        "schema_version",
        "ok",
        "version",
        "latest_version",
        "installed_version",
        "update_available",
        "updated",
        "installer",
        "can_upgrade",
        "blocker",
        "checked_only",
        "restart_required",
        "daemon_running",
        "next_steps",
    }
    assert runner.calls == []

    code, payload = json_out(capsys, "upgrade", "--json")
    assert code == 0
    assert payload["updated"] is True
    assert payload["installed_version"] == latest
    assert payload["restart_required"] is True
    assert runner.calls[0][-1] == "snow-agent"


def test_cli_text_upgrade_mentions_a_running_daemon(capsys, config: Path, monkeypatch) -> None:
    latest = bump(__version__)
    patch_upgrade(monkeypatch, pip_info(), releases(__version__, latest), Runner(latest))
    monkeypatch.setattr(services.daemon, "_daemon_is_running", lambda: True)
    code, out, err = cli(capsys, "upgrade")
    assert code == 0
    assert err == ""
    assert f"Updated snow-agent {__version__} -> {latest} (pip)." in out
    assert "This process is still" in out
    assert "Workers already running" in out
    assert "next: snow-agent --version" in out
    assert "next: snow-agent daemon stop" in out
    assert "next: snow-agent daemon start" in out


def test_cli_check_text_when_current(capsys, config: Path, monkeypatch) -> None:
    patch_upgrade(monkeypatch, pip_info(), releases(__version__))
    code, out, err = cli(capsys, "upgrade", "--check")
    assert code == 0
    assert err == ""
    assert out.strip() == f"snow-agent {__version__} is up to date."


def test_cli_hides_index_credentials(capsys, config: Path, monkeypatch) -> None:
    real_fetch = upgrade_mod.fetch_pypi_payload

    def open(request, timeout: float = 0):
        raise urllib.error.URLError("https://user:SECRETTOKEN@example.com/simple")

    monkeypatch.setattr(
        upgrade_mod,
        "fetch_pypi_payload",
        lambda opener=None: real_fetch(opener=open),
    )
    code, out, err = cli(capsys, "upgrade", "--json")
    assert code == 1
    assert "SECRETTOKEN" not in out + err
    assert "upgrade_check_failed" in out
    assert "https://example.com/simple" in out


def test_upgrade_rejects_an_unexpected_argument(capsys) -> None:
    code, payload = json_out(capsys, "upgrade", "now", "--json")
    assert code == 1
    assert payload["error"]["code"] == "unexpected_argument"


# ---- proxy selection (curl-compatible) ---------------------------------------


_PROXY_ENV = (
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "socks_proxy",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "SOCKS_PROXY",
    # CA settings the trust tests set themselves. A developer's machine may
    # carry any of them, and each one changes what the version check trusts.
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "PIP_CERT",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "PIP_CONFIG_FILE",
)


@pytest.fixture
def clean_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _PROXY_ENV:
        monkeypatch.delenv(name, raising=False)


def _closed_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _listen() -> socket.socket:
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    return sock


def _serve(handler) -> socket.socket:
    listener = _listen()

    def loop() -> None:
        while True:
            try:
                conn, _addr = listener.accept()
            except OSError:
                return
            threading.Thread(target=handler, args=(conn,), daemon=True).start()

    threading.Thread(target=loop, daemon=True).start()
    return listener


def _read_header(conn) -> bytes:
    data = bytearray()
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(1)
        if not chunk:
            break
        data += chunk
        if len(data) > 65536:
            break
    return bytes(data)


def _bridge(left, right) -> None:
    def pipe(src, dst) -> None:
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            pass
        finally:
            try:
                dst.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    threads = [
        threading.Thread(target=pipe, args=(left, right), daemon=True),
        threading.Thread(target=pipe, args=(right, left), daemon=True),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)


def _make_cert(tmp_path: Path) -> tuple[Path, Path]:
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "1",
            "-nodes",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )
    return cert, key


def _trust(cert: Path) -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.load_verify_locations(cafile=str(cert))
    context.set_alpn_protocols(["http/1.1"])
    return context


def _start_origin(cert: Path, key: Path) -> socket.socket:
    body = json.dumps(
        {"releases": {"9.9.9": [{"yanked": False, "packagetype": "bdist_wheel"}]}}
    ).encode()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)

    def handler(conn) -> None:
        try:
            tls = ctx.wrap_socket(conn, server_side=True)
            if not _read_header(tls):
                return
            prefix = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/json\r\n"
                + f"Content-Length: {len(body)}\r\n".encode()
                + b"Connection: close\r\n\r\n"
            )
            tls.sendall(prefix + body)
            tls.close()
        except OSError:
            pass

    return _serve(handler)


def _tunnel_to(header: bytes):
    line = header.split(b"\r\n", 1)[0].decode()
    target = line.split()[1]
    host, _, port_s = target.rpartition(":")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    return line, socket.create_connection((host, int(port_s)), timeout=5)


def _start_http_proxy(hits: list[str], *, auth: str | None = None) -> socket.socket:
    def handler(conn) -> None:
        remote = None
        try:
            header = _read_header(conn)
            if not header:
                return
            if auth is not None and auth.encode() not in header:
                conn.sendall(
                    b"HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\n\r\n"
                )
                return
            line, remote = _tunnel_to(header)
            hits.append(line)
            conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            _bridge(conn, remote)
        except OSError:
            pass
        finally:
            for item in (remote, conn):
                if item is None:
                    continue
                try:
                    item.close()
                except OSError:
                    pass

    return _serve(handler)


def _recvn(conn, size: int) -> bytes:
    data = b""
    while len(data) < size:
        chunk = conn.recv(size - len(data))
        if not chunk:
            raise ConnectionError("closed")
        data += chunk
    return data


def _start_socks(hits: list[str]) -> socket.socket:
    def handler(conn) -> None:
        remote = None
        try:
            version, nmethods = _recvn(conn, 2)
            conn.recv(nmethods)
            if version != 5:
                hits.append(f"not-socks5:{version}")
                return
            conn.sendall(b"\x05\x00")
            version, _cmd, _rsv, atyp = _recvn(conn, 4)
            if atyp == 1:
                host = socket.inet_ntoa(_recvn(conn, 4))
            elif atyp == 3:
                host = _recvn(conn, _recvn(conn, 1)[0]).decode()
            elif atyp == 4:
                host = socket.inet_ntop(socket.AF_INET6, _recvn(conn, 16))
            else:
                return
            port = int.from_bytes(_recvn(conn, 2), "big")
            hits.append(f"socks5 {host}:{port}")
            remote = socket.create_connection((host, port), timeout=5)
            conn.sendall(b"\x05\x00\x00\x01" + socket.inet_aton("0.0.0.0") + b"\x00\x00")
            _bridge(conn, remote)
        except OSError:
            hits.append("socks-error")
        finally:
            for item in (remote, conn):
                if item is None:
                    continue
                try:
                    item.close()
                except OSError:
                    pass

    return _serve(handler)


def _start_https_proxy(cert: Path, key: Path, hits: list[str]) -> socket.socket:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)

    def handler(conn) -> None:
        remote = None
        try:
            tls = ctx.wrap_socket(conn, server_side=True)
            header = _read_header(tls)
            line, remote = _tunnel_to(header)
            hits.append(line)
            tls.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            _bridge(tls, remote)
        except OSError:
            pass
        finally:
            for item in (remote, conn):
                if item is None:
                    continue
                try:
                    item.close()
                except OSError:
                    pass

    return _serve(handler)


def _use_origin(monkeypatch, origin: socket.socket, context: ssl.SSLContext | None) -> None:
    port = origin.getsockname()[1]
    monkeypatch.setattr(upgrade_mod, "PYPI_JSON_URL", f"https://127.0.0.1:{port}/pypi/snow-agent/json")
    monkeypatch.setattr(upgrade_mod, "_PYPI_HOSTS", frozenset({"127.0.0.1"}))
    if context is not None:
        monkeypatch.setattr(upgrade_mod, "_client_context", lambda: context)


def test_normalize_proxy_matches_curl_forms() -> None:
    assert upgrade_mod._normalize_proxy("127.0.0.1:9", "https") == "http://127.0.0.1:9"
    assert upgrade_mod._normalize_proxy("http://127.0.0.1:9", "socks") == "socks5://127.0.0.1:9"
    assert upgrade_mod._normalize_proxy("socks5h://127.0.0.1:9", "all") == "socks5h://127.0.0.1:9"
    assert upgrade_mod._normalize_proxy("proxy.example", "https") == "http://proxy.example:1080"
    assert upgrade_mod._normalize_proxy("http://[::1]:9", "https") == "http://[::1]:9"


def test_failure_reason_keeps_the_os_error_text() -> None:
    err = urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))
    text = upgrade_mod._failure_reason(err)
    assert "Connection refused" in text
    assert text != "URLError"


def test_all_proxy_http_reads_pypi_json(clean_proxy, monkeypatch, tmp_path: Path) -> None:
    cert, key = _make_cert(tmp_path)
    origin = _start_origin(cert, key)
    hits: list[str] = []
    proxy = _start_http_proxy(hits)
    monkeypatch.setenv("all_proxy", f"http://127.0.0.1:{proxy.getsockname()[1]}")
    _use_origin(monkeypatch, origin, _trust(cert))
    payload = fetch_pypi_payload()
    assert "9.9.9" in payload["releases"]
    assert hits and hits[0].startswith("CONNECT 127.0.0.1:")


def test_schemeless_https_proxy_and_https_proxy_wins(
    clean_proxy, monkeypatch, tmp_path: Path
) -> None:
    cert, key = _make_cert(tmp_path)
    origin = _start_origin(cert, key)
    hits: list[str] = []
    proxy = _start_http_proxy(hits)
    monkeypatch.setenv("https_proxy", f"127.0.0.1:{proxy.getsockname()[1]}")
    monkeypatch.setenv("all_proxy", f"http://127.0.0.1:{_closed_port()}")
    _use_origin(monkeypatch, origin, _trust(cert))
    assert "9.9.9" in fetch_pypi_payload()["releases"]
    assert hits and hits[0].startswith("CONNECT ")


def test_http_proxy_alone_does_not_proxy_https(clean_proxy, monkeypatch, tmp_path: Path) -> None:
    cert, key = _make_cert(tmp_path)
    origin = _start_origin(cert, key)
    monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{_closed_port()}")
    _use_origin(monkeypatch, origin, _trust(cert))
    assert "9.9.9" in fetch_pypi_payload()["releases"]


def test_no_proxy_bypasses_all_proxy(clean_proxy, monkeypatch, tmp_path: Path) -> None:
    cert, key = _make_cert(tmp_path)
    origin = _start_origin(cert, key)
    monkeypatch.setenv("all_proxy", f"http://127.0.0.1:{_closed_port()}")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    _use_origin(monkeypatch, origin, _trust(cert))
    assert "9.9.9" in fetch_pypi_payload()["releases"]


def test_all_proxy_socks5_reads_pypi_json(clean_proxy, monkeypatch, tmp_path: Path) -> None:
    cert, key = _make_cert(tmp_path)
    origin = _start_origin(cert, key)
    hits: list[str] = []
    proxy = _start_socks(hits)
    monkeypatch.setenv("all_proxy", f"socks5://127.0.0.1:{proxy.getsockname()[1]}")
    _use_origin(monkeypatch, origin, _trust(cert))
    assert "9.9.9" in fetch_pypi_payload()["releases"]
    assert any(item.startswith("socks5 127.0.0.1:") for item in hits)


def test_system_proxy_without_env(clean_proxy, monkeypatch, tmp_path: Path) -> None:
    cert, key = _make_cert(tmp_path)
    origin = _start_origin(cert, key)
    hits: list[str] = []
    proxy = _start_http_proxy(hits)
    port = proxy.getsockname()[1]
    monkeypatch.setattr(upgrade_mod, "_proxy_map", lambda: {"https": f"127.0.0.1:{port}"})
    # The origin is loopback. A system bypass list that includes 127.0.0.1
    # would skip the injected proxy and never exercise this path.
    monkeypatch.setattr(urllib.request, "proxy_bypass", lambda _host: False)
    _use_origin(monkeypatch, origin, _trust(cert))
    assert "9.9.9" in fetch_pypi_payload()["releases"]
    assert hits and hits[0].startswith("CONNECT ")


def test_system_socks_proxy_uses_socks(clean_proxy, monkeypatch, tmp_path: Path) -> None:
    cert, key = _make_cert(tmp_path)
    origin = _start_origin(cert, key)
    hits: list[str] = []
    proxy = _start_socks(hits)
    port = proxy.getsockname()[1]
    monkeypatch.setattr(upgrade_mod, "_proxy_map", lambda: {"socks": f"http://127.0.0.1:{port}"})
    # Same loopback bypass as the HTTP system-proxy test: isolate selection
    # from this machine's operating-system exception list.
    monkeypatch.setattr(urllib.request, "proxy_bypass", lambda _host: False)
    _use_origin(monkeypatch, origin, _trust(cert))
    assert "9.9.9" in fetch_pypi_payload()["releases"]
    assert any(item.startswith("socks5 ") for item in hits)


def test_https_scheme_proxy_tunnels_with_tls(clean_proxy, monkeypatch, tmp_path: Path) -> None:
    cert, key = _make_cert(tmp_path)
    origin = _start_origin(cert, key)
    hits: list[str] = []
    proxy = _start_https_proxy(cert, key, hits)
    monkeypatch.setenv("https_proxy", f"https://127.0.0.1:{proxy.getsockname()[1]}")
    _use_origin(monkeypatch, origin, _trust(cert))
    assert "9.9.9" in fetch_pypi_payload()["releases"]
    assert hits and hits[0].startswith("CONNECT ")


def test_proxy_basic_auth_is_sent_and_not_echoed(clean_proxy, monkeypatch, tmp_path: Path) -> None:
    cert, key = _make_cert(tmp_path)
    origin = _start_origin(cert, key)
    hits: list[str] = []
    token = "Basic " + base64.b64encode(b"user:SECRETTOKEN").decode("ascii")
    proxy = _start_http_proxy(hits, auth=token)
    port = proxy.getsockname()[1]
    monkeypatch.setenv("https_proxy", f"http://user:SECRETTOKEN@127.0.0.1:{port}")
    _use_origin(monkeypatch, origin, _trust(cert))
    payload = fetch_pypi_payload()
    assert "9.9.9" in payload["releases"]
    assert hits and "SECRETTOKEN" not in hits[0]


def test_tls_verification_stays_enabled(clean_proxy, monkeypatch, tmp_path: Path) -> None:
    cert, key = _make_cert(tmp_path)
    origin = _start_origin(cert, key)
    hits: list[str] = []
    proxy = _start_http_proxy(hits)
    monkeypatch.setenv("all_proxy", f"http://127.0.0.1:{proxy.getsockname()[1]}")
    _use_origin(monkeypatch, origin, None)
    with pytest.raises(SnowError) as caught:
        fetch_pypi_payload()
    assert caught.value.code == "upgrade_check_failed"
    # The system trust store reports the rejection in the user's language.
    reason = caught.value.details["reason"]
    assert reason.startswith("SSLCertVerificationError")
    assert "('" not in reason
    assert hits and hits[0].startswith("CONNECT ")


def test_proxy_connect_tries_the_next_address(clean_proxy, monkeypatch, tmp_path: Path) -> None:
    cert, key = _make_cert(tmp_path)
    origin = _start_origin(cert, key)
    hits: list[str] = []
    proxy = _start_http_proxy(hits)
    proxy_port = proxy.getsockname()[1]
    closed = _closed_port()
    real_getaddrinfo = upgrade_mod.socket.getaddrinfo

    def fake(host, port, *args, **kwargs):
        if host == "proxy.test":
            return [
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", closed)),
                (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", port)),
            ]
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(upgrade_mod.socket, "getaddrinfo", fake)
    monkeypatch.setenv("https_proxy", f"http://proxy.test:{proxy_port}")
    _use_origin(monkeypatch, origin, _trust(cert))
    assert "9.9.9" in fetch_pypi_payload()["releases"]
    assert hits and hits[0].startswith("CONNECT ")


# ---- installer trust (system store and configured CA bundles) -----------------

# What a managed network looks like to the version check: the endpoint serves
# a chain issued by a root that is in the operating system's certificate
# store or in a CA bundle given to pip, uv or OpenSSL, and nowhere in
# OpenSSL's default paths.
INSTALLER_STEP = (
    "Or upgrade without the PyPI check: /usr/bin/python3 -m pip install --upgrade"
    " --disable-pip-version-check snow-agent"
)
LEAF_EXTENSIONS = (
    "basicConstraints=CA:FALSE\n"
    "keyUsage=digitalSignature,keyEncipherment\n"
    "extendedKeyUsage=serverAuth\n"
    "subjectAltName=IP:127.0.0.1\n"
)


def _openssl(*args: str) -> None:
    subprocess.run(["openssl", *args], check=True, capture_output=True)


def _make_chain(directory: Path) -> tuple[Path, Path, Path]:
    """A private root, and the leaf for 127.0.0.1 that it signed."""
    directory.mkdir(parents=True, exist_ok=True)
    root = directory / "root.pem"
    root_key = directory / "root-key.pem"
    request = directory / "leaf.csr"
    extensions = directory / "leaf.ext"
    leaf = directory / "leaf.pem"
    leaf_key = directory / "leaf-key.pem"
    _openssl(
        "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-keyout", str(root_key), "-out", str(root),
        "-subj", "/CN=corp-root", "-addext", "basicConstraints=critical,CA:TRUE",
    )
    _openssl(
        "req", "-newkey", "rsa:2048", "-nodes",
        "-keyout", str(leaf_key), "-out", str(request), "-subj", "/CN=127.0.0.1",
    )
    extensions.write_text(LEAF_EXTENSIONS)
    _openssl(
        "x509", "-req", "-in", str(request), "-CA", str(root), "-CAkey", str(root_key),
        "-CAcreateserial", "-out", str(leaf), "-days", "1", "-extfile", str(extensions),
    )
    return root, leaf, leaf_key


def _intercepted_origin(monkeypatch, tmp_path: Path) -> Path:
    """Serve PyPI's JSON under the private chain; return its root bundle."""
    root, leaf, key = _make_chain(tmp_path / "chain")
    _use_origin(monkeypatch, _start_origin(leaf, key), None)
    return root


def test_trusted_context_uses_the_system_store_and_keeps_verifying() -> None:
    context = upgrade_tls.trusted_context()
    assert isinstance(context, truststore.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


def test_trusted_context_falls_back_to_openssl_without_truststore(monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "truststore", None)
    context = upgrade_tls.trusted_context()
    assert type(context) is ssl.SSLContext
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


def test_trusted_context_loads_configured_bundles_and_skips_broken_ones(
    clean_proxy, monkeypatch, tmp_path: Path
) -> None:
    # get_ca_certs() exists on the plain context only.
    monkeypatch.setitem(sys.modules, "truststore", None)
    first, _, _ = _make_chain(tmp_path / "one")
    second, _, _ = _make_chain(tmp_path / "two")
    missing = tmp_path / "missing.pem"
    monkeypatch.setenv("SSL_CERT_FILE", str(missing))
    monkeypatch.setenv("PIP_CERT", str(first))
    monkeypatch.setenv("CURL_CA_BUNDLE", str(second))
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(second))
    context = upgrade_tls.trusted_context()
    configured = {ssl.PEM_cert_to_DER_cert(path.read_text()) for path in (first, second)}
    assert configured <= set(context.get_ca_certs(binary_form=True))
    assert upgrade_tls._ca_locations() == [
        {"cafile": str(missing)},
        {"cafile": str(first)},
        {"cafile": str(second)},
    ]


def test_system_store_rejects_what_it_does_not_trust(clean_proxy, monkeypatch, tmp_path):
    _intercepted_origin(monkeypatch, tmp_path)
    with pytest.raises(SnowError) as caught:
        fetch_pypi_payload()
    assert caught.value.code == "upgrade_check_failed"
    assert caught.value.details["reason"].startswith("SSLCertVerificationError")


def test_bundle_configured_for_pip_or_requests_lets_the_check_through(
    clean_proxy, monkeypatch, tmp_path: Path
) -> None:
    root = _intercepted_origin(monkeypatch, tmp_path)
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(root))
    assert "9.9.9" in fetch_pypi_payload()["releases"]


def test_pip_config_cert_lets_the_check_through(clean_proxy, monkeypatch, tmp_path):
    root = _intercepted_origin(monkeypatch, tmp_path)
    config = tmp_path / "pip.conf"
    # Only the cert setting is read; the index URL is left alone.
    config.write_text(
        "[install]\n"
        "index-url = https://user:SECRETTOKEN@example.com/simple\n"
        f"cert = {root}\n"
    )
    monkeypatch.setenv("PIP_CONFIG_FILE", os.devnull)
    with pytest.raises(SnowError) as caught:
        fetch_pypi_payload()
    assert caught.value.code == "upgrade_check_failed"

    monkeypatch.setenv("PIP_CONFIG_FILE", str(config))
    assert "9.9.9" in fetch_pypi_payload()["releases"]


def test_pip_config_cert_is_read_from_every_pip_location(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    site = tmp_path / "prefix"
    user = tmp_path / "xdg" / "pip"
    legacy = home / ".pip"
    for directory in (site, user, legacy):
        directory.mkdir(parents=True)
    (site / "pip.conf").write_text(f"[install]\ncert = {tmp_path / 'site-ca.pem'}\n")
    (legacy / "pip.conf").write_text("[global]\nindex-url = https://example.com/simple\n")
    # pip substitutes environment variables in its settings.
    (user / "pip.conf").write_text("[global]\ncert = ${CORP_BUNDLE}\n")
    override = tmp_path / "override.conf"
    override.write_text(f"[global]\ncert = {tmp_path / 'override-ca.pem'}\n")
    monkeypatch.setattr(upgrade_tls, "_GLOBAL_PIP_CONFIG_DIRS", ())
    monkeypatch.setattr(upgrade_tls.sys, "prefix", str(site))
    monkeypatch.setattr(upgrade_tls.Path, "home", lambda: home)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("PIP_CONFIG_FILE", str(override))
    monkeypatch.setenv("CORP_BUNDLE", str(tmp_path / "user-ca.pem"))
    assert upgrade_tls._pip_config_certs() == [
        str(tmp_path / "override-ca.pem"),
        str(tmp_path / "site-ca.pem"),
        str(tmp_path / "user-ca.pem"),
    ]

    # pip reads no configuration file at all when this is os.devnull.
    monkeypatch.setenv("PIP_CONFIG_FILE", os.devnull)
    assert upgrade_tls._pip_config_files() == []
    assert upgrade_tls._pip_config_certs() == []


def test_check_failure_offers_the_installers_own_command(capsys, config: Path, monkeypatch):
    def unreachable(request, timeout: float = 0):
        raise urllib.error.URLError(ssl.SSLCertVerificationError("untrusted"))

    real_fetch = fetch_pypi_payload
    monkeypatch.setattr(
        upgrade_mod,
        "fetch_pypi_payload",
        lambda opener=None: real_fetch(opener=unreachable),
    )
    monkeypatch.setattr(upgrade_mod, "inspect_install", pip_info)
    code, payload = json_out(capsys, "upgrade", "--check", "--json")
    assert code == 1
    assert payload["error"]["next_steps"][-1] == INSTALLER_STEP

    # Nothing is installed over an editable checkout, so nothing is offered.
    monkeypatch.setattr(
        upgrade_mod,
        "inspect_install",
        lambda: classify_install(
            make_env(direct_url={"url": "file:///src", "dir_info": {"editable": True}})
        ),
    )
    code, out, err = cli(capsys, "upgrade", "--check")
    assert code == 1
    assert "upgrade_check_failed" in err
    assert "Or upgrade without the PyPI check" not in out + err
