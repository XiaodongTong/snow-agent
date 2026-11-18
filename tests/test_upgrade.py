"""Tests for ``snow upgrade``: version selection, install kind, and the CLI."""

from __future__ import annotations

import json
import subprocess
import urllib.error
from pathlib import Path

import pytest

from snow_agent import __version__
from snow_agent.cli.app import run_cli
from snow_agent.core import services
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
    assert caught.value.details["reason"] == "URLError"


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
    assert uv.command == ("/usr/bin/uv", "tool", "upgrade", "snow-agent")

    uv_by_path = classify_install(
        make_env(prefix="/opt/uv/tools/snow-agent", uv_bin="/usr/bin/uv")
    )
    assert uv_by_path.installer == "uv"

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
    monkeypatch.setattr(services, "_daemon_is_running", lambda: True)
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


def test_upgrade_rejects_an_unexpected_argument(capsys) -> None:
    code, payload = json_out(capsys, "upgrade", "now", "--json")
    assert code == 1
    assert payload["error"]["code"] == "unexpected_argument"
