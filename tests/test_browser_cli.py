"""CLI, session isolation, attach safety, doctor and readonly-shell tests for ``snow browser``."""

from __future__ import annotations

import json
import stat
import sys
from pathlib import Path

import pytest

from snow_agent.cli.app import run_cli
from snow_agent.core import browser_runtime as rt
from snow_agent.core import browser_sessions as bs
from snow_agent.core.agent_shell_readonly import is_readonly_shell


def _cli(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = run_cli(list(args))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _json_cli(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, dict]:
    code, out, _ = _cli(capsys, *args)
    return code, json.loads(out)


FAKE_PW_CLI = """\
#!{python}
import json
import os
import pathlib
import sys

state_file = pathlib.Path(os.environ["SNOW_FAKE_PW_STATE"])
log_file = pathlib.Path(os.environ["SNOW_FAKE_PW_LOG"])

cfg = json.loads(state_file.read_text(encoding="utf-8")) if state_file.is_file() else {{}}
argv = sys.argv[1:]
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"cwd": os.getcwd(), "argv": argv}}) + "\\n")

if argv == ["--version"]:
    print("playwright-cli 0.2.0")
    sys.exit(0)

if argv[:2] == ["list", "--all"]:
    outputs = cfg.get("list_outputs")
    if isinstance(outputs, list) and outputs:
        text = outputs.pop(0)
        cfg["list_outputs"] = outputs
        state_file.write_text(json.dumps(cfg), encoding="utf-8")
        sys.stdout.write(text)
    else:
        sys.stdout.write(cfg.get("list_output", ""))
    sys.exit(int(cfg.get("list_exit", 0)))

# Locate subcommand after optional -s=...
sub = None
for tok in argv:
    if not tok.startswith("-"):
        sub = tok
        break

if sub == "attach":
    if cfg.get("attach_fail"):
        sys.stderr.write("attach failed: connection refused\\n")
        sys.exit(1)
    print("Attached to browser")
    sys.exit(0)

if sub == "open":
    print("Opened page")
    sys.exit(int(cfg.get("open_exit", 0)))

if sub == "snapshot":
    out_dir = pathlib.Path(os.getcwd()) / ".playwright-cli"
    out_dir.mkdir(parents=True, exist_ok=True)
    snap = out_dir / "page-001.yml"
    snap.write_text("- document:\\n  - heading 'Example' [ref=e1]\\n", encoding="utf-8")
    print(f"Snapshot saved to {{snap}}")
    sys.exit(0)

if sub == "screenshot":
    out_dir = pathlib.Path(os.getcwd()) / ".playwright-cli"
    out_dir.mkdir(parents=True, exist_ok=True)
    shot = out_dir / "page-001.png"
    shot.write_bytes(b"\\x89PNG\\r\\n\\x1a\\nfakepng")
    print(f"Screenshot saved to {{shot}}")
    sys.exit(0)

if sub == "detach":
    print("Detached")
    sys.exit(0)

if sub == "close":
    print("Closed isolated browser")
    sys.exit(0)

if sub == "fail-cmd":
    sys.stderr.write("element not found\\n")
    sys.exit(3)

print("ok: " + " ".join(argv))
sys.exit(0)
"""


def _install_fake_env(
    tmp_path: Path,
    snow_config: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    pw_state: dict | None = None,
    install_pw: bool = True,
) -> tuple[Path, Path]:
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir(parents=True, exist_ok=True)

    node = bin_dir / "node"
    node.write_text(f"#!{sys.executable}\nprint('v22.14.0')\n", encoding="utf-8")
    node.chmod(0o755)

    state_file = tmp_path / "pw-state.json"
    log_file = tmp_path / "pw-log.jsonl"
    state_file.write_text(json.dumps(pw_state or {}), encoding="utf-8")
    monkeypatch.setenv("SNOW_FAKE_PW_STATE", str(state_file))
    monkeypatch.setenv("SNOW_FAKE_PW_LOG", str(log_file))

    npm = bin_dir / "npm"
    npm_script = (
        f"#!{sys.executable}\n"
        "import os, pathlib\n"
        "dest = pathlib.Path(os.getcwd()) / 'node_modules' / '.bin' / 'playwright-cli'\n"
        "dest.parent.mkdir(parents=True, exist_ok=True)\n"
        f"dest.write_text({FAKE_PW_CLI.format(python=sys.executable)!r}, encoding='utf-8')\n"
        "dest.chmod(0o755)\n"
    )
    npm.write_text(npm_script, encoding="utf-8")
    npm.chmod(0o755)

    if sys.platform == "win32":
        from _platform_checks import windows_launcher

        node.with_suffix(".exe").write_bytes(windows_launcher(node.read_text()))
        target = rt.managed_playwright_cli_bin(snow_config)
        driver = bin_dir / "playwright.py"
        driver.write_text(FAKE_PW_CLI.format(python=sys.executable), encoding="utf-8")
        wrapper = f'@"{sys.executable}" "{driver}" %*'
        npm.with_suffix(".cmd").write_text(f'@"{sys.executable}" "{npm}" %*')
        npm.write_text(
            "from pathlib import Path\n"
            f"dest = Path({str(target)!r})\n"
            "dest.parent.mkdir(parents=True, exist_ok=True)\n"
            f"dest.write_text({wrapper!r})\n", encoding="utf-8",
        )
        if install_pw:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(wrapper)
    elif install_pw:
        managed_pw = rt.managed_playwright_cli_bin(snow_config)
        managed_pw.parent.mkdir(parents=True, exist_ok=True)
        managed_pw.write_text(FAKE_PW_CLI.format(python=sys.executable), encoding="utf-8")
        managed_pw.chmod(stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP)

    monkeypatch.setenv("PATH", str(bin_dir))
    chrome = rt.BrowserBinaryInfo(channel="chrome", name="Google Chrome", path="/fake/Chrome")
    monkeypatch.setattr(rt, "detect_system_browsers", lambda: [chrome])
    monkeypatch.setattr(bs, "detect_system_browsers", lambda: [chrome])
    return state_file, log_file


def _read_pw_log(log_file: Path) -> list[dict]:
    if not log_file.is_file():
        return []
    return [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]


# ---- Help & offline contract ---------------------------------------------------


def test_browser_help_is_offline_and_never_creates_config(
    snow_config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for argv in (
        ("browser", "--help"),
        ("browser", "setup", "--help"),
        ("browser", "status", "--help"),
        ("browser", "connect", "--help"),
        ("browser", "run", "--help"),
        ("browser", "clean", "--help"),
    ):
        code, out, _ = _cli(capsys, *argv)
        assert code == 0
        assert "USAGE" in out

    code, payload = _json_cli(capsys, "help", "browser", "run", "--format", "json")
    assert code == 0
    assert payload["path"] == ["browser", "run"]
    assert not snow_config.exists()


# ---- list --all parser ---------------------------------------------------------


def test_parse_list_all_output_handles_cdp_extension_and_needs_enable() -> None:
    disabled_md = (
        "### Browsers available to attach via CDP.\n"
        "- chrome:\n"
        "  - data-dir: /Users/me/Library/Application Support/Google/Chrome\n"
        "  - attach (extension): `playwright-cli attach --extension=chrome`\n"
        "  - attach (remote debugging): enable at chrome://inspect/#remote-debugging\n"
    )
    parsed = bs.parse_list_all_output(disabled_md)
    assert len(parsed["needs_enable"]) == 1
    assert parsed["needs_enable"][0]["channel"] == "chrome"
    assert [t["mode"] for t in parsed["attachable"]] == ["extension"]

    enabled_md = (
        "### Browsers\n"
        "- default:\n"
        "  - status: open\n"
        "  - browser-type: chrome (attached)\n"
        "### Browsers available to attach via CDP.\n"
        "- chrome:\n"
        "  - data-dir: /Users/me/Library/Application Support/Google/Chrome\n"
        "  - attach (remote debugging): `playwright-cli attach --cdp=chrome`\n"
    )
    parsed2 = bs.parse_list_all_output(enabled_md)
    assert parsed2["attachable"][0]["attach_arg"] == "--cdp=chrome"
    assert parsed2["active_sessions"] == [
        {"name": "default", "attached": True, "status": "open", "browser": "chrome (attached)"}
    ]


# ---- status & setup CLI --------------------------------------------------------


def test_browser_status_read_only_when_uninstalled(
    tmp_path: Path, snow_config: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.setattr(rt, "detect_system_browsers", lambda: [])

    code, payload = _json_cli(capsys, "browser", "status", "--json")
    assert code == 0
    assert payload["ok"] is True
    assert payload["ready"] is False
    assert payload["node"]["source"] == "missing"
    assert payload["playwright_cli"]["source"] == "missing"
    assert payload["live_probe"]["probed"] is False
    assert not snow_config.exists()


def test_browser_setup_cli_json_and_text(
    tmp_path: Path, snow_config: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    _install_fake_env(tmp_path, snow_config, monkeypatch, install_pw=False)
    code, payload = _json_cli(capsys, "browser", "setup", "--json")
    assert code == 0
    assert payload["ok"] is True
    assert payload["playwright_cli"]["source"] == "managed"
    assert payload["preferred_channel"] == "chrome"
    assert Path(payload["config_path"]).is_file()

    code, out, _ = _cli(capsys, "browser", "status")
    assert code == 0
    assert "browser runtime: ready" in out
    assert "Google Chrome" in out


# ---- connect CLI ---------------------------------------------------------------


def test_browser_connect_attaches_immediately_and_polls_until_ready(
    tmp_path: Path, snow_config: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    cdp_ready = (
        "### Browsers available to attach via CDP.\n"
        "- chrome:\n"
        "  - attach (remote debugging): `playwright-cli attach --cdp=chrome`\n"
    )
    cdp_off = (
        "### Browsers available to attach via CDP.\n"
        "- chrome:\n"
        "  - attach (remote debugging): enable at chrome://inspect/#remote-debugging\n"
    )

    # 1. Immediate attach with --wait 0s
    _install_fake_env(tmp_path, snow_config, monkeypatch, pw_state={"list_output": cdp_ready})
    code, payload = _json_cli(capsys, "browser", "connect", "--wait", "0s", "--json")
    assert code == 0
    assert payload["connected"] is True
    assert payload["mode"] == "cdp"
    assert payload["channel"] == "chrome"

    # 2. Immediate probe fails cleanly when not attachable
    state_file, _ = _install_fake_env(
        tmp_path, snow_config, monkeypatch, pw_state={"list_output": cdp_off}
    )
    code, payload = _json_cli(capsys, "browser", "connect", "--wait", "0s", "--json")
    assert code == 1
    assert payload["error"]["code"] == "browser_not_attachable"
    assert any("chrome://inspect/#remote-debugging" in s for s in payload["error"]["next_steps"])

    # 3. Polling succeeds when Chrome enables remote debugging on second poll
    state_file.write_text(json.dumps({"list_outputs": [cdp_off, cdp_ready]}), encoding="utf-8")
    monkeypatch.setattr("snow_agent.core.browser_sessions.time.sleep", lambda _s: None)
    result = bs.connect_browser(mode="cdp", wait_s=5.0, poll_interval_s=0.01)
    assert result["connected"] is True
    assert result["mode"] == "cdp"


# ---- run CLI: lazy bootstrap, isolation, attach modes, safety guard ------------


def test_browser_run_lazy_bootstraps_and_isolates_artifacts(
    tmp_path: Path, snow_config: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    workspace = tmp_path / "user-workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    _, log_file = _install_fake_env(tmp_path, snow_config, monkeypatch, install_pw=False)

    # Explicit isolation works without a live browser and still bootstraps lazily.
    code, payload = _json_cli(
        capsys, "browser", "run", "--isolated", "--json", "open", "https://example.com"
    )
    assert code == 0
    assert payload["bootstrapped"] is True
    assert payload["mode"] == "isolated"
    assert payload["attached"] is False
    assert Path(payload["session_dir"]).resolve() == bs.session_dir("default").resolve()

    # Subsequent snapshot & screenshot land inside session_dir, workspace stays empty.
    code, snap_res = _json_cli(capsys, "browser", "run", "--isolated", "--json", "--", "snapshot")
    assert code == 0
    assert len(snap_res["artifacts"]) == 1
    assert snap_res["artifacts"][0].endswith("page-001.yml")
    assert snap_res["artifacts"][0].startswith(str(bs.session_dir("default").resolve()))

    code, shot_res = _json_cli(
        capsys, "browser", "run", "--isolated", "--json", "--", "screenshot", "--full-page"
    )
    assert code == 0
    assert len(shot_res["artifacts"]) == 1
    assert shot_res["artifacts"][0].endswith("page-001.png")

    # User's git workspace must remain completely untouched.
    assert list(workspace.iterdir()) == []

    # Verify managed --config was passed on `open`, and not overridden when user passes one.
    entries = _read_pw_log(log_file)
    open_entry = next(e for e in entries if "open" in e["argv"])
    assert any(a.startswith("--config=") for a in open_entry["argv"])
    assert Path(open_entry["cwd"]).resolve() == bs.session_dir("default").resolve()

    code, _ = _json_cli(
        capsys,
        "browser",
        "run",
        "--isolated",
        "--json",
        "--",
        "open",
        "https://example.com",
        "--config=/custom/cfg.json",
    )
    assert code == 0
    last_open = _read_pw_log(log_file)[-1]
    assert last_open["argv"].count("--config=/custom/cfg.json") == 1
    assert sum(1 for a in last_open["argv"] if a.startswith("--config=")) == 1


_CHROME_OFF = """### Browsers available to attach
- chrome:
  - attach (remote debugging): enable at chrome://inspect/#remote-debugging
"""
_CHROME_ON = """### Browsers available to attach
- chrome:
  - attach (remote debugging): `playwright-cli attach --cdp=remote-debugging://chrome`
"""
_EXTENSIONS = """### Browser profiles available to attach
- chrome - Personal:
  - attach (extension): `playwright-cli attach --cdp="extension://chrome/Profile 1"`
- chrome - Work:
  - attach (extension): `playwright-cli attach --cdp="extension://chrome/Profile 2"`
"""
_ACTIVE = """### Browsers
sessions/daily:
- daily:
  - status: open
  - browser-type: chrome (attached)
"""


@pytest.mark.parametrize("state", [
    {"list_output": _CHROME_OFF},
    {"list_output": _CHROME_ON, "attach_fail": True},
    {"list_output": _CHROME_ON, "list_exit": 1},
])
def test_default_never_falls_back_to_an_isolated_window(
    tmp_path, snow_config, monkeypatch, capsys, state
):
    _, log = _install_fake_env(tmp_path, snow_config, monkeypatch, pw_state=state)
    code, result = _json_cli(
        capsys, "browser", "run", "--session", "daily", "--json", "--",
        "open", "https://example.com", "--headed",
    )
    assert code == 1 and result["error"]["code"] == "browser_not_attachable"
    steps = " ".join(result["error"]["next_steps"])
    assert "snow browser connect --session daily" in steps and "--isolated" not in steps
    assert all("open" not in call["argv"] and "tab-new" not in call["argv"]
               for call in _read_pw_log(log))
    if state.get("list_exit"):
        assert not any("attach" in call["argv"] for call in _read_pw_log(log))


def test_authorize_once_then_open_and_reuse_same_tab_session(
    tmp_path, snow_config, monkeypatch, capsys
):
    state, log = _install_fake_env(
        tmp_path, snow_config, monkeypatch, pw_state={"list_output": _CHROME_OFF}
    )
    opened = []
    monkeypatch.setattr(bs, "_open_debug_settings", lambda probe: opened.append(probe))
    monkeypatch.setattr(bs.time, "sleep", lambda _: None)
    session_args = ("--session", "daily", "--json")
    code, result = _json_cli(capsys, "browser", "connect", *session_args, "--wait", "0s")
    assert code == 1 and opened == []
    assert "--isolated" not in str(result)

    state.write_text(json.dumps({"list_outputs": [_CHROME_OFF, _CHROME_OFF, _CHROME_ON],
                                 "list_output": _ACTIVE}))
    code, result = _json_cli(capsys, "browser", "connect", *session_args)
    assert code == 0 and result["channel"] == "chrome"
    assert len(opened) == 1
    run = ("browser", "run", *session_args, "--")
    code, result = _json_cli(capsys, *run, "open", "https://example.com", "--headed")
    assert code == 0 and result["attached"] and result["mode"] == "cdp"
    assert _read_pw_log(log)[-1]["argv"] == ["-s=daily", "tab-new", "https://example.com"]
    code, result = _json_cli(capsys, *run, "snapshot")
    assert code == 0 and result["attached"]
    calls = [entry["argv"] for entry in _read_pw_log(log)]
    assert sum("attach" in args for args in calls) == 1
    assert all("open" not in args for args in calls)
    assert any("--cdp=remote-debugging://chrome" in args for args in calls)

    # Neither an old disk record nor a matching name in another workspace is live.
    for output in (_ACTIVE.replace("sessions/daily", "sessions/other"),
                   _ACTIVE.replace(" (attached)", ""), _CHROME_OFF):
        state.write_text(json.dumps({"list_output": output}))
        code, result = _json_cli(capsys, *run, "snapshot")
        assert code == 1 and result["error"]["code"] == "browser_not_attachable"
        code, status = _json_cli(capsys, "browser", "status", "--json")
        assert code == 0 and status["sessions"][0]["attached"] is False


def test_profile_specific_extension_preserves_spaces_and_isolation_boundary(
    tmp_path, snow_config, monkeypatch, capsys
):
    targets = bs.parse_list_all_output(_EXTENSIONS)["attachable"]
    assert [t["attach_arg"] for t in targets] == [
        "--cdp=extension://chrome/Profile 1", "--cdp=extension://chrome/Profile 2"
    ]
    _, log = _install_fake_env(
        tmp_path, snow_config, monkeypatch, pw_state={"list_output": _CHROME_OFF + _EXTENSIONS}
    )
    run = ("browser", "run", "--session", "daily", "--json")
    code, result = _json_cli(capsys, *run, "--", "open")
    assert code == 0 and result["mode"] == "extension"
    assert _read_pw_log(log)[-2]["argv"][2] == "--cdp=extension://chrome/Profile 1"
    assert _read_pw_log(log)[-1]["argv"] == ["-s=daily", "tab-new"]
    for args in (
        ("--isolated", "--", "open"),
        ("--", "-s=other", "open"),
        ("--", "open", "--profile=other"),
        ("--", "--browser", "chrome", "open"),
        ("--", "tab-new", "--isolated-context=x"),
    ):
        code, result = _json_cli(capsys, *run, *args)
        assert code == 1 and result["error"]["code"] == "invalid_arguments"
    code, result = _json_cli(
        capsys, "browser", "run", "--attach", "none", "--session", "clean", "--json",
        "--", "open", "https://example.com", "--headed",
    )
    assert code == 0 and result["mode"] == "isolated"
    assert _read_pw_log(log)[-1]["argv"][:4] == [
        "-s=clean", "open", "https://example.com", "--headed"
    ]


def test_edge_guidance_opens_only_settings_and_keeps_manual_fallback(monkeypatch):
    probe = bs.parse_list_all_output(_CHROME_OFF.replace("chrome:", "msedge:", 1)
                                     .replace("chrome://", "edge://"))
    edge = rt.BrowserBinaryInfo(channel="msedge", name="Microsoft Edge", path="/fake/Edge")
    monkeypatch.setattr(bs, "detect_system_browsers", lambda: [edge])
    commands = []

    def launch(args, **kwargs):
        commands.append(args)
        raise OSError("not available")

    monkeypatch.setattr(bs.subprocess, "Popen", launch)
    bs._open_debug_settings(probe)
    assert commands == [["/fake/Edge", "edge://inspect/#remote-debugging"]]
    assert "edge://inspect/#remote-debugging" in bs.connect_instructions("auto", probe)[0]


def test_browser_run_attach_auto_cdp_and_safety_guard(
    tmp_path: Path, snow_config: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    cdp_ready = (
        "### Browsers available to attach via CDP.\n"
        "- chrome:\n"
        "  - attach (remote debugging): `playwright-cli attach --cdp=chrome`\n"
    )
    state_file, log_file = _install_fake_env(
        tmp_path, snow_config, monkeypatch, pw_state={"list_output": cdp_ready}
    )

    # --attach auto attaches to Chrome via CDP and reports mode="cdp".
    code, payload = _json_cli(capsys, "browser", "run", "--json", "--", "snapshot")
    assert code == 0
    assert payload["mode"] == "cdp"
    assert payload["attached"] is True

    # Safety guard refuses `close` and `close-all` while attached.
    for dangerous in ("close", "close-all"):
        code, err_payload = _json_cli(capsys, "browser", "run", "--json", "--", dangerous)
        assert code == 1
        assert err_payload["error"]["code"] == "browser_attached_close_blocked"
        steps = " ".join(err_payload["error"]["next_steps"])
        assert "tab-close" in steps and "detach" in steps

    # Detach clears attached state.
    code, detach_res = _json_cli(capsys, "browser", "run", "--json", "--", "detach")
    assert code == 0
    assert detach_res["exit_code"] == 0

    # After detach + no CDP, --attach cdp fails clearly pointing to `snow browser connect`.
    state_file.write_text(json.dumps({"list_output": ""}), encoding="utf-8")
    code, err_payload = _json_cli(
        capsys, "browser", "run", "--attach", "cdp", "--json", "--", "snapshot"
    )
    assert code == 1
    assert err_payload["error"]["code"] == "browser_not_attachable"
    assert any("snow browser connect" in s for s in err_payload["error"]["next_steps"])

    # Isolated `close` is allowed when not attached.
    code, close_res = _json_cli(
        capsys, "browser", "run", "--isolated", "--json", "--", "close"
    )
    assert code == 0
    assert close_res["mode"] == "isolated"

    # Non-zero target exit code propagates.
    code, fail_res = _json_cli(
        capsys, "browser", "run", "--isolated", "--json", "--", "fail-cmd"
    )
    assert code == 3
    assert fail_res["ok"] is False
    assert fail_res["exit_code"] == 3


# ---- clean CLI -----------------------------------------------------------------


def test_browser_clean_removes_artifacts_without_closing_chrome(
    tmp_path: Path, snow_config: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    _, log_file = _install_fake_env(tmp_path, snow_config, monkeypatch)

    for sess in ("default", "work"):
        code, _ = _json_cli(
            capsys, "browser", "run", "--isolated", "--session", sess, "--json", "--", "snapshot"
        )
        assert code == 0
    before_calls = len(_read_pw_log(log_file))

    code, payload = _json_cli(capsys, "browser", "clean", "--session", "work", "--json")
    assert code == 0
    assert payload["removed"] == ["work"]
    assert not bs.session_dir("work").exists()
    assert bs.session_dir("default").exists()

    code, payload = _json_cli(capsys, "browser", "clean", "--all", "--json")
    assert code == 0
    assert payload["removed"] == ["default"]
    assert not bs.session_dir("default").exists()

    # Clean must never invoke playwright-cli (e.g. never calls close/close-all).
    assert len(_read_pw_log(log_file)) == before_calls

    # Passing both --session and --all is rejected.
    code, err_payload = _json_cli(
        capsys, "browser", "clean", "--session", "work", "--all", "--json"
    )
    assert code == 1
    assert err_payload["error"]["code"] == "invalid_arguments"


# ---- doctor --only browser -----------------------------------------------------


def test_doctor_browser_domain(
    tmp_path: Path, snow_config: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    cdp_ready = (
        "### Browsers available to attach via CDP.\n"
        "- chrome:\n"
        "  - attach (remote debugging): `playwright-cli attach --cdp=chrome`\n"
    )
    state, _ = _install_fake_env(
        tmp_path, snow_config, monkeypatch, pw_state={"list_output": cdp_ready}
    )
    code, payload = _json_cli(capsys, "doctor", "--only", "browser", "--json")
    assert code == 0
    assert [c["id"] for c in payload["categories"]] == ["browser"]
    checks = {c["id"]: c for c in payload["categories"][0]["checks"]}
    assert checks["browser.node"]["status"] == "pass"
    assert checks["browser.cli"]["status"] == "pass"
    assert checks["browser.chrome"]["status"] == "pass"
    assert checks["browser.attach"]["status"] == "pass"
    state.write_text(json.dumps({"list_output": _CHROME_OFF}))
    code, payload = _json_cli(capsys, "doctor", "--only", "browser", "--json")
    assert code == 0
    checks = {c["id"]: c for c in payload["categories"][0]["checks"]}
    assert checks["browser.attach"]["status"] == "warn"
    assert "snow browser connect" in " ".join(checks["browser.attach"]["next_steps"])


# ---- agent_shell_readonly classification for snow browser ----------------------


@pytest.mark.parametrize(
    "command",
    [
        "snow browser --help",
        "snow-agent browser --help",
        "snow browser status",
        "snow browser status --json",
        "snow-agent browser status --json",
        "snow browser run --help",
        "snow browser run -- --help",
        "snow browser run --isolated open https://example.com",
        "snow browser run -- open https://example.com",
        "snow browser run --session s1 --attach auto -- goto https://example.com",
        "snow browser run -- snapshot",
        "snow browser run -- screenshot --full-page",
        "snow browser run -- console",
        "snow browser run -- network",
        "snow browser run -- list",
        "snow browser run -- tab-list",
        "snow browser run -- tab-select 2",
        "snow browser run -- pdf",
        "snow browser run -- title",
        "snow browser run -- url",
        "snow-agent browser run --session=test -- snapshot",
    ],
)
def test_browser_readonly_shell_commands(command: str) -> None:
    assert is_readonly_shell(command), command


@pytest.mark.parametrize(
    "command",
    [
        "snow browser setup",
        "snow browser setup --force",
        "snow browser clean",
        "snow browser clean --all",
        "snow browser connect",
        "snow browser connect --mode cdp",
        "snow browser run -- click e5",
        "snow browser run -- dblclick e5",
        "snow browser run -- fill e5 hello",
        "snow browser run -- type hello",
        "snow browser run -- press Enter",
        "snow browser run -- select e5 opt",
        "snow browser run -- check e5",
        "snow browser run -- uncheck e5",
        "snow browser run -- upload e5 /tmp/a.txt",
        "snow browser run -- eval 'document.title'",
        "snow browser run -- run-code 'await page.click(\"a\")'",
        "snow browser run -- state-save auth.json",
        "snow browser run -- cookie-set a b",
        "snow browser run -- cookie-delete a",
        "snow browser run -- localstorage-set k v",
        "snow browser run -- sessionstorage-set k v",
        "snow browser run -- close",
        "snow browser run -- close-all",
        "snow browser run -- screenshot --filename=/tmp/out.png",
        "snow browser run -- screenshot --filename=../out.png",
        "snow browser run -- pdf --output=page.pdf",
        "snow agent run 'hello'",
        "snow",
    ],
)
def test_browser_mutating_shell_commands_are_not_readonly(command: str) -> None:
    assert not is_readonly_shell(command), command
