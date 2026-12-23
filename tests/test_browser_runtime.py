"""Unit tests for managed Node LTS bootstrap, @playwright/cli install, and config."""

from __future__ import annotations

import hashlib
import io
import json
import stat
import sys
import tarfile
from pathlib import Path

import pytest

from snow_agent.core import browser_runtime as rt
from snow_agent.core.errors import SnowError


def _write_exec(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP)
    return path


def _make_fake_node(bin_dir: Path, version: str = "v22.14.0") -> Path:
    node = _write_exec(
        bin_dir / "node",
        f"#!{sys.executable}\nimport sys\nprint({version!r})\n",
    )
    _write_exec(
        bin_dir / "npm",
        f"#!{sys.executable}\n"
        "import json, os, pathlib, stat, sys\n"
        "log = os.environ.get('SNOW_TEST_NPM_LOG')\n"
        "if log:\n"
        "    with open(log, 'a', encoding='utf-8') as fh:\n"
        "        fh.write(json.dumps({'cwd': os.getcwd(), 'argv': sys.argv[1:]}) + '\\n')\n"
        "bin_path = pathlib.Path(os.getcwd()) / 'node_modules' / '.bin' / 'playwright-cli'\n"
        "bin_path.parent.mkdir(parents=True, exist_ok=True)\n"
        "bin_path.write_text("
        "'#!/bin/sh\\nif [ \"$1\" = \"--version\" ]; then echo 0.1.9; exit 0; fi\\nexit 0\\n')\n"
        "bin_path.chmod(0o755)\n",
    )
    return node


def _build_node_tarball(
    archive: Path,
    folder_name: str,
    version: str = "v22.14.0",
    *,
    traversal: bool = False,
) -> str:
    archive.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, "w:gz") as tar:
        if traversal:
            info = tarfile.TarInfo(name="../escape.txt")
            data = b"bad"
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        node_script = f"#!{sys.executable}\nimport sys\nprint({version!r})\n".encode()
        info = tarfile.TarInfo(name=f"{folder_name}/bin/node")
        info.size = len(node_script)
        info.mode = 0o755
        tar.addfile(info, io.BytesIO(node_script))

        npm_script = f"#!{sys.executable}\nimport sys\nprint('10.9.0')\n".encode()
        npm_info = tarfile.TarInfo(name=f"{folder_name}/bin/npm")
        npm_info.size = len(npm_script)
        npm_info.mode = 0o755
        tar.addfile(npm_info, io.BytesIO(npm_script))
    return hashlib.sha256(archive.read_bytes()).hexdigest()


def test_parse_node_version_and_sha256sums() -> None:
    assert rt.parse_node_version("v22.14.0\n") == ("22.14.0", 22)
    assert rt.parse_node_version("18.19.1") == ("18.19.1", 18)
    assert rt.parse_node_version("not-a-version") == (None, None)

    digest = "a" * 64
    sums = f"{digest}  node-v22.14.0-darwin-arm64.tar.gz\n{'b' * 64} *other.tar.xz\n"
    assert rt.parse_sha256sums(sums, "node-v22.14.0-darwin-arm64.tar.gz") == digest
    assert rt.parse_sha256sums(sums, "other.tar.xz") == "b" * 64
    assert rt.parse_sha256sums(sums, "missing.tar.gz") is None


def test_node_platform_arch_mapping() -> None:
    assert rt._node_platform_arch("darwin", "arm64") == ("darwin", "arm64", "tar.gz")
    assert rt._node_platform_arch("darwin", "x86_64") == ("darwin", "x64", "tar.gz")
    assert rt._node_platform_arch("linux", "x86_64") == ("linux", "x64", "tar.xz")
    assert rt._node_platform_arch("linux", "aarch64") == ("linux", "arm64", "tar.xz")
    with pytest.raises(SnowError) as err:
        rt._node_platform_arch("win32", "AMD64")
    assert err.value.code == "browser_unsupported_platform"


def test_detect_node_system_and_managed_fallback(
    tmp_path: Path, snow_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sys_bin = tmp_path / "sys-bin"
    _make_fake_node(sys_bin, "v22.5.0")
    monkeypatch.setenv("PATH", str(sys_bin))

    info = rt.detect_node()
    assert info.source == "system"
    assert info.version == "22.5.0"
    assert info.meets_requirement is True

    # System Node < 20 with no managed Node reports meets_requirement=False.
    old_bin = tmp_path / "old-bin"
    _make_fake_node(old_bin, "v18.20.0")
    monkeypatch.setenv("PATH", str(old_bin))
    old_info = rt.detect_node()
    assert old_info.source == "system"
    assert old_info.major == 18
    assert old_info.meets_requirement is False

    # Adding a managed Node >= 20 takes over.
    _make_fake_node(rt.runtime_node_dir() / "bin", "v22.14.0")
    managed = rt.detect_node()
    assert managed.source == "managed"
    assert managed.major == 22
    assert managed.meets_requirement is True

    # Empty PATH and empty config dir reports missing without creating config dir.
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    fresh_cfg = tmp_path / "fresh-config"
    missing = rt.detect_node(fresh_cfg)
    assert missing.source == "missing"
    assert not fresh_cfg.exists()


def test_install_managed_node_verifies_sha256_and_extracts_atomically(
    tmp_path: Path, snow_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    os_name, arch_name, ext = rt._node_platform_arch()
    folder = f"node-v22.14.0-{os_name}-{arch_name}"
    filename = f"{folder}.{ext}"
    tarball = tmp_path / "dist" / filename
    sha = _build_node_tarball(tarball, folder, "v22.14.0")
    sums_bytes = f"{sha}  {filename}\n".encode()

    monkeypatch.setattr(rt, "_download_bytes", lambda url, **kw: sums_bytes)

    def fake_download_to_file(url: str, dest: Path, **kw: object) -> str:
        raw = tarball.read_bytes()
        dest.write_bytes(raw)
        return hashlib.sha256(raw).hexdigest()

    monkeypatch.setattr(rt, "_download_to_file", fake_download_to_file)

    info = rt.install_managed_node(version="22.14.0")
    assert info.source == "managed"
    assert info.version == "22.14.0"
    assert info.meets_requirement is True
    assert rt.managed_node_bin().is_file()

    # Checksum mismatch leaves the previous managed installation intact.
    monkeypatch.setattr(
        rt, "_download_bytes", lambda url, **kw: f"{'0' * 64}  {filename}\n".encode()
    )
    with pytest.raises(SnowError) as err:
        rt.install_managed_node(version="22.14.0")
    assert err.value.code == "browser_node_checksum_mismatch"
    assert rt.managed_node_bin().is_file()


def test_install_managed_node_rejects_path_traversal(
    tmp_path: Path, snow_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    os_name, arch_name, ext = rt._node_platform_arch()
    folder = f"node-v22.14.0-{os_name}-{arch_name}"
    filename = f"{folder}.{ext}"
    tarball = tmp_path / "bad" / filename
    sha = _build_node_tarball(tarball, folder, traversal=True)

    monkeypatch.setattr(rt, "_download_bytes", lambda url, **kw: f"{sha}  {filename}\n".encode())

    def fake_download(url: str, dest: Path, **kw: object) -> str:
        raw = tarball.read_bytes()
        dest.write_bytes(raw)
        return hashlib.sha256(raw).hexdigest()

    monkeypatch.setattr(rt, "_download_to_file", fake_download)
    with pytest.raises(SnowError) as err:
        rt.install_managed_node(version="22.14.0")
    assert err.value.code == "browser_node_extract_failed"
    assert not (snow_config / "runtime" / "escape.txt").exists()


def test_setup_browser_runtime_installs_local_cli_and_prefers_system_chrome(
    tmp_path: Path, snow_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sys_bin = tmp_path / "sys-bin"
    _make_fake_node(sys_bin, "v22.10.0")
    npm_log = tmp_path / "npm.jsonl"
    monkeypatch.setenv("PATH", str(sys_bin))
    monkeypatch.setenv("SNOW_TEST_NPM_LOG", str(npm_log))

    chrome = rt.BrowserBinaryInfo(channel="chrome", name="Google Chrome", path="/fake/Chrome")
    monkeypatch.setattr(rt, "detect_system_browsers", lambda: [chrome])

    browser_install_calls: list[bool] = []
    monkeypatch.setattr(
        rt,
        "install_playwright_browser",
        lambda *a, **kw: browser_install_calls.append(True) or {"installed": True},
    )

    result = rt.setup_browser_runtime()
    assert result["node"]["source"] == "system"
    assert result["playwright_cli"]["source"] == "managed"
    assert result["preferred_channel"] == "chrome"
    assert result["browser_installed"] is False
    assert not browser_install_calls

    cfg = json.loads(rt.managed_cli_config_path().read_text(encoding="utf-8"))
    assert cfg == {"browser": {"browserName": "chromium", "launchOptions": {"channel": "chrome"}}}

    # Verify npm ran inside <config_dir>/tools/playwright-cli without -g.
    npm_calls = [json.loads(line) for line in npm_log.read_text(encoding="utf-8").splitlines()]
    assert len(npm_calls) == 1
    assert Path(npm_calls[0]["cwd"]).resolve() == rt.playwright_tool_dir().resolve()
    assert "-g" not in npm_calls[0]["argv"]
    assert "--no-audit" in npm_calls[0]["argv"]
    assert "--no-fund" in npm_calls[0]["argv"]
    assert "@playwright/cli" in npm_calls[0]["argv"]


def test_setup_no_install_node_fails_when_node_below_20(
    tmp_path: Path, snow_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_bin = tmp_path / "old-bin"
    _make_fake_node(old_bin, "v18.0.0")
    monkeypatch.setenv("PATH", str(old_bin))
    with pytest.raises(SnowError) as err:
        rt.setup_browser_runtime(install_node=False)
    assert err.value.code == "browser_node_required"


def test_setup_installs_bundled_browser_when_no_system_chrome_or_flag_passed(
    tmp_path: Path, snow_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sys_bin = tmp_path / "sys-bin"
    _make_fake_node(sys_bin, "v22.10.0")
    monkeypatch.setenv("PATH", str(sys_bin))
    monkeypatch.setattr(rt, "detect_system_browsers", lambda: [])

    calls: list[str] = []
    monkeypatch.setattr(
        rt,
        "install_playwright_browser",
        lambda cli, node, **kw: calls.append(str(cli.path)) or {"installed": True},
    )

    result = rt.setup_browser_runtime()
    assert result["preferred_channel"] is None
    assert result["browser_installed"] is True
    assert len(calls) == 1
    cfg = json.loads(rt.managed_cli_config_path().read_text(encoding="utf-8"))
    assert cfg == {"browser": {"browserName": "chromium"}}
