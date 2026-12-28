"""Locale-independent process identity (daemon / worker / agent liveness).

``ps`` renders ``lstart`` in the caller's locale, so a start time recorded by
a daemon started under one locale must still match when a later CLI process
reads the same pid under another (regression: ``daemon status`` misreported a
running daemon as stopped after a locale switch). These tests pin the read to
the C locale and prove the identity comparison normalises the recorded
formats (C, zh, ja) instead of comparing raw text.
"""

from __future__ import annotations

import json
import os
import stat
import sys

import pytest

from snow_agent.core import util
from snow_agent.core.util import process_alive, process_start_time
from snow_agent.runtime.daemon import DaemonControl

C_TIME = "Wed Nov 18 14:13:23 2026"
ZH_TIME = "三 11月/18 14:13:23 2026"
JA_TIME = "水 11/18 14:13:23 2026"
OTHER_SECOND_C = "Wed Nov 18 14:13:24 2026"
OTHER_SECOND_ZH = "三 11月/18 14:13:24 2026"
DEAD_PID = 999999

FAKE_PS = """\
#!{python}
import os, sys
if os.environ.get("LC_ALL") == "C":
    sys.stdout.write("{c_time}\\n")
else:
    sys.stdout.write("{zh_time}\\n")
"""


@pytest.fixture
def locale_ps(tmp_path, monkeypatch):
    """A fake ``ps`` that mimics macOS: zh format unless LC_ALL=C."""
    bin_dir = tmp_path / "fake-ps-bin"
    bin_dir.mkdir()
    fake = bin_dir / "ps"
    fake.write_text(
        FAKE_PS.format(python=sys.executable, c_time=C_TIME, zh_time=ZH_TIME),
        encoding="utf-8",
    )
    fake.chmod(stat.S_IRWXU)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("LC_ALL", "zh_CN.UTF-8")
    return fake


def test_process_start_time_pins_c_locale(locale_ps) -> None:
    """The caller's locale never leaks into the recorded start time."""
    if os.name == "nt":
        assert process_start_time(os.getpid()).startswith("win:")
        return
    assert process_start_time(os.getpid()) == C_TIME
    # the legacy path still sees the caller's locale, for old-format records
    assert util._native_start_time(os.getpid()) == ZH_TIME


def test_real_ps_output_is_locale_stable(monkeypatch) -> None:
    """With the real ps, a zh_CN caller still gets parseable C-format text."""
    monkeypatch.setenv("LC_ALL", "zh_CN.UTF-8")
    start = process_start_time(os.getpid())
    assert start is not None
    if os.name == "nt":
        assert start.startswith("win:") and start[4:].isdigit()
    else:
        assert util._parse_ps_start_time(start) is not None
    assert process_alive(os.getpid(), start) is True


def test_start_time_parsing_handles_padding() -> None:
    """Single-digit days are space-padded differently per ps flavour."""
    assert util._parse_ps_start_time("Wed Nov  8 14:13:23 2026") == (
        2026, 11, 8, 14, 13, 23
    )
    assert util._parse_ps_start_time("三 11月/8 14:13:23 2026") == (
        2026, 11, 8, 14, 13, 23
    )
    assert util._parse_ps_start_time("not a timestamp") is None


def test_identity_matches_across_recorded_locales(monkeypatch) -> None:
    """Records in C, zh or ja format all identify the same running process."""
    monkeypatch.setattr(util.pp, "WINDOWS", False)
    monkeypatch.setattr(util, "process_start_time", lambda pid: C_TIME)
    monkeypatch.setattr(util, "_native_start_time", lambda pid: ZH_TIME)
    assert process_alive(4242, C_TIME) is True
    assert process_alive(4242, ZH_TIME) is True
    assert process_alive(4242, JA_TIME) is True


def test_identity_detects_exit_and_pid_reuse(monkeypatch) -> None:
    """A dead pid and a recycled pid stay non-alive in every locale."""
    assert process_alive(None, C_TIME) is False
    monkeypatch.setattr(util, "process_start_time", lambda pid: None)
    assert process_alive(4242, C_TIME) is False
    monkeypatch.setattr(util.pp, "WINDOWS", False)
    monkeypatch.setattr(util, "process_start_time", lambda pid: C_TIME)
    monkeypatch.setattr(util, "_native_start_time", lambda pid: ZH_TIME)
    # same pid, different start second: the pid was recycled
    assert process_alive(4242, OTHER_SECOND_C) is False
    assert process_alive(4242, OTHER_SECOND_ZH) is False
    # a record no parser understands is only trusted via the raw fallback
    exotic = "mer 18 nov. 14:13:23 2026"
    assert process_alive(4242, exotic) is False
    monkeypatch.setattr(util, "_native_start_time", lambda pid: exotic)
    assert process_alive(4242, exotic) is True


def test_no_recorded_time_still_checks_existence(monkeypatch) -> None:
    monkeypatch.setattr(util.pp, "WINDOWS", False)
    monkeypatch.setattr(util, "process_start_time", lambda pid: C_TIME)
    assert process_alive(4242) is True
    assert process_alive(4242, None) is True
    assert process_alive(4242, "") is True


def test_daemon_pid_file_with_legacy_zh_time_is_recognized(
    snow_config, monkeypatch
) -> None:
    """A daemon.pid written by an old zh-locale build still reports running."""
    snow_config.mkdir(parents=True)
    pid_file = snow_config / "daemon.pid"
    pid_file.write_text(
        json.dumps({"pid": os.getpid(), "started_at": ZH_TIME}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(util.pp, "WINDOWS", False)
    monkeypatch.setattr(util, "process_start_time", lambda pid: C_TIME)
    control = DaemonControl()
    assert control.running_pid() == os.getpid()
    assert control.is_running() is True
    # a pid file whose second differs means the pid was recycled: not running
    pid_file.write_text(
        json.dumps({"pid": os.getpid(), "started_at": OTHER_SECOND_ZH}) + "\n",
        encoding="utf-8",
    )
    assert control.running_pid() is None


def test_daemon_pid_file_missing_or_dead(snow_config) -> None:
    """No pid file or a dead pid both report not running (real ps read)."""
    control = DaemonControl()
    assert control.running_pid() is None
    assert control.status()["running"] is False
    pid_file = snow_config / "daemon.pid"
    pid_file.write_text(
        json.dumps({"pid": DEAD_PID, "started_at": C_TIME}) + "\n",
        encoding="utf-8",
    )
    assert control.running_pid() is None
