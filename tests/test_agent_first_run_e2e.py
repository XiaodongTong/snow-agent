"""Interactive first-run regression over the real CLI process.

Unit and pilot tests replace collaborators at their seams (fetch, session
factory); these tests compose the real chain instead: ``python -m
snow_agent agent chat`` under a pseudo-terminal, the real catalog loader,
the real model discovery and the real save path. models.dev and one
OpenAI-protocol provider are played by a local HTTP server, so the chain
runs offline and deterministically. The covered chain is the one a new
user actually hits first: TTY check → setup wizard → catalog → provider →
credentials → endpoint model listing → save models.yaml → reload → chat
screen, plus the catalog-unreachable error path with a working Retry, and
the terminal-disconnect contract: closing the PTY master ends both the
wizard and the chat process by themselves instead of leaving a 100% CPU
orphan behind.
"""

from __future__ import annotations

import fcntl
import json
import os
import pty
import re
import select
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="the PTY harness is POSIX-only")

#: Strips cursor/mode escape sequences so screen assertions see plain text.
_CSI_RE = re.compile(
    r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b\][^\x07]*(?:\x07|\x1b\\)|\x1b[()][A-Za-z0-9]|\x1b[=>]|\r"
)

_DOWN = "\x1b[B"
_ENTER = "\r"
_TAB = "\t"

#: A saved configuration so the chat screen starts without the wizard; the
#: endpoint is never contacted (no turn is sent before the master closes).
_CHAT_MODELS_YAML = """\
default_model: e2e-chat-model
models:
  - id: e2e-chat-model
    provider: e2e
    protocol: openai
    base_url: http://127.0.0.1:1/v1
    model: e2e-chat-model
    api_key_file: k.env
"""


class LocalEndpoints:
    """Offline stand-in for models.dev and one OpenAI-protocol provider.

    The catalog document advertises exactly one provider whose API base
    points back at this server, so the same port serves ``/api.json`` and
    ``/v1/models``. ``catalog_broken`` flips the catalog route to HTTP 503
    to exercise the unreachable-catalog path.
    """

    def __init__(self) -> None:
        self.catalog_broken = False
        self.catalog_requests = 0
        self.models_requests = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - http.server API name
                if self.path.startswith("/v1/models"):
                    outer.models_requests += 1
                    payload = {"object": "list", "data": [{"id": "glm-e2e-a"}, {"id": "glm-e2e-b"}]}
                    self._reply(200, json.dumps(payload).encode("utf-8"))
                    return
                outer.catalog_requests += 1
                if outer.catalog_broken:
                    self._reply(503, b"catalog offline")
                    return
                self._reply(200, json.dumps(outer.catalog_document()).encode("utf-8"))

            def _reply(self, status: int, body: bytes) -> None:
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def catalog_document(self) -> dict:
        return {
            "zhipu": {
                "name": "Zhipu GLM (e2e)",
                "api": self.base_url,
                "env": ["ZHIPUAI_API_KEY"],
                "models": {
                    "glm-e2e-a": {
                        "name": "GLM E2E A",
                        "reasoning": True,
                        "reasoning_options": [{"type": "effort", "values": ["low", "high"]}],
                    },
                    "glm-e2e-b": {"reasoning": False},
                },
            }
        }

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}/v1"

    @property
    def catalog_url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}/api.json"

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class PtyCli:
    """``python -m snow_agent`` under a pseudo-terminal.

    Proxy variables are stripped from the child environment so loopback
    requests cannot be hijacked by a system proxy; the pattern check runs
    against the accumulated buffer every loop turn, not only after fresh
    output (a quiet TUI keeps rendering nothing while staying healthy).
    """

    def __init__(self, args: list[str], *, env: dict[str, str], cwd: Path) -> None:
        child_env = {
            key: value
            for key, value in os.environ.items()
            if key.lower() not in ("http_proxy", "https_proxy", "all_proxy")
        }
        child_env.update(
            TERM="xterm-256color",
            NO_PROXY="127.0.0.1,localhost",
        )
        child_env.update(env)
        master, slave = pty.openpty()
        # A real window size: textual renders badly with the 0x0 default.
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 100, 0, 0))
        self._master: int | None = master
        self._buf = b""
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "snow_agent", *args],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=child_env,
            cwd=cwd,
            start_new_session=True,
        )
        os.close(slave)

    def send(self, keys: str) -> None:
        if self._master is None:
            raise AssertionError("the PTY master is already closed")
        os.write(self._master, keys.encode("utf-8"))

    def screen_text(self) -> str:
        plain = _CSI_RE.sub("", self._buf.decode("utf-8", "replace"))
        return "\n".join(line.strip() for line in plain.splitlines() if line.strip())

    def wait_for(self, needle: str, *, timeout: float = 45.0) -> str:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and self.proc.poll() is None:
            if needle in self.screen_text():
                return self.screen_text()
            if self._master is None:
                break
            ready, _, _ = select.select([self._master], [], [], 0.25)
            if not ready:
                continue
            try:
                chunk = os.read(self._master, 65536)
            except OSError:
                break
            if not chunk:
                break
            self._buf += chunk
        screen = self.screen_text()
        assert needle in screen, (
            f"expected {needle!r} on screen within {timeout}s;"
            f" exit={self.proc.poll()}; screen was:\n{screen}"
        )
        return screen

    def close_master(self) -> None:
        """Close the master side without signalling the child in any way.

        The child keeps its slave fds and runs in its own session, so no
        kernel signal reaches it: a timely exit therefore proves the TUI
        reacts to the disconnected terminal itself.
        """
        if self._master is not None:
            os.close(self._master)
            self._master = None

    def wait_exit(self, *, timeout: float = 10.0) -> int | None:
        """Wait for a self-triggered exit; ``None`` means it never ended."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and self.proc.poll() is None:
            time.sleep(0.1)
        return self.proc.poll()

    def close(self) -> None:
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        if self._master is not None:
            os.close(self._master)
            self._master = None


def _first_run_env(config_dir: Path, catalog_url: str) -> dict[str, str]:
    return {
        "SNOW_AGENT_CONFIG_DIR": str(config_dir),
        "SNOW_AGENT_CATALOG_URL": catalog_url,
    }


def _press(cli: PtyCli, *keys: str, gap: float = 0.4) -> None:
    """Send keys as separate writes with gaps.

    One burst can overtake stage mounting: ``call_after_refresh(...).focus()``
    has not landed yet when the bytes arrive, so the keystrokes hit whatever
    was focused before. Separate writes with a settle gap land reliably.
    """
    for key in keys:
        cli.send(key)
        time.sleep(gap)


def test_first_run_wizard_saves_config_and_enters_chat(tmp_path: Path) -> None:
    endpoints = LocalEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cli = PtyCli(
        ["agent", "chat"],
        env=_first_run_env(config_dir, endpoints.catalog_url),
        cwd=workspace,
    )
    try:
        # Provider stage: one catalog provider behind "Custom endpoint".
        cli.wait_for("Pick a model provider")
        cli.wait_for("Zhipu GLM (e2e)")
        time.sleep(0.4)  # settle: the option list takes focus after refresh
        # Two downs cover both highlight origins (first option or none).
        _press(cli, _DOWN, _DOWN, _ENTER)

        # Credentials stage with the catalog-prefilled base URL.
        cli.wait_for("Provider: Zhipu GLM (e2e)")
        cli.wait_for(endpoints.base_url)
        time.sleep(0.4)  # settle: focus moves to the base URL input
        _press(cli, _TAB, "e2e-key-1", _ENTER)

        # Model stage: the live endpoint listing, enriched by catalog metadata.
        cli.wait_for("2 models (endpoint)")
        time.sleep(0.4)  # settle: the model list takes focus after refresh
        # Down first: a fresh OptionList has no highlight, so enter alone
        # would select nothing and tab would skip the still-disabled Save
        # button onto Back.
        _press(cli, _DOWN, _ENTER, _TAB, _ENTER)

        # After save the CLI reloads the config and starts the chat screen.
        cli.wait_for("model: zhipu/glm-e2e-a")
    finally:
        cli.close()
        endpoints.stop()

    assert endpoints.catalog_requests >= 1
    assert endpoints.models_requests >= 1
    # The real save path wrote models.yaml; catalog metadata enriched reasoning.
    from snow_agent.core.agent_models import load_models_config, read_api_key

    config = load_models_config(config_dir / "models.yaml")
    assert [entry.id for entry in config.entries] == ["zhipu/glm-e2e-a", "zhipu/glm-e2e-b"]
    assert config.default_id == "zhipu/glm-e2e-a"
    assert read_api_key(config.entries[0]) == "e2e-key-1"
    assert config.entries[0].reasoning is True
    assert config.entries[0].reasoning_options == ({"type": "effort", "values": ["low", "high"]},)
    # The real catalog loader cached its copy inside the config directory.
    assert (config_dir / "provider-catalog.json").is_file()


def test_first_run_catalog_failure_shows_error_then_retry_recovers(tmp_path: Path) -> None:
    endpoints = LocalEndpoints()
    endpoints.catalog_broken = True
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cli = PtyCli(
        ["agent", "chat"],
        env=_first_run_env(config_dir, endpoints.catalog_url),
        cwd=workspace,
    )
    try:
        cli.wait_for("provider_catalog_unavailable")
        cli.wait_for("Retry")
        assert cli.proc.poll() is None  # the wizard survives the failure
        failed_requests = endpoints.catalog_requests
        assert failed_requests >= 1

        endpoints.catalog_broken = False
        time.sleep(0.4)  # settle before keystrokes reach the mounted button
        # AUTO_FOCUS only runs at app start, so tab first grabs the Retry
        # button focus, then enter presses it.
        _press(cli, _TAB, _ENTER)
        cli.wait_for("Pick a model provider")
    finally:
        cli.close()
        endpoints.stop()

    assert endpoints.catalog_requests >= failed_requests + 1


def test_agent_chat_without_tty_prints_structured_error(tmp_path: Path) -> None:
    """The real process boundary: no TTY means a structured error, not a hang."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key.lower() not in ("http_proxy", "https_proxy", "all_proxy")
    }
    env.update(_first_run_env(tmp_path / "config", "http://127.0.0.1:1/api.json"))
    result = subprocess.run(
        [sys.executable, "-m", "snow_agent", "agent", "chat"],
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
        timeout=60,
    )
    assert result.returncode == 1
    assert "agent_chat_not_interactive" in result.stderr


def test_pty_master_close_exits_wizard_process(tmp_path: Path) -> None:
    """Closing the PTY master must end the wizard process by itself.

    The child runs in its own session without a controlling terminal, so no
    SIGHUP reaches it: the exit proves the TUI stops polling the dead
    descriptor instead of spinning at 100% CPU as an orphan.
    """
    endpoints = LocalEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    # Bare entry point with no saved configuration: the first-run wizard.
    cli = PtyCli([], env=_first_run_env(config_dir, endpoints.catalog_url), cwd=workspace)
    try:
        cli.wait_for("Welcome to the snow-agent assistant.")
        assert cli.proc.poll() is None
    finally:
        endpoints.stop()
    cli.close_master()
    exit_code = cli.wait_exit(timeout=10.0)
    assert exit_code is not None, (
        f"the wizard kept running after the master closed; exit={cli.proc.poll()}"
    )
    cli.close()


def test_pty_master_close_exits_chat_process(tmp_path: Path) -> None:
    """The same disconnect behaviour on the chat screen of a configured agent."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "models.yaml").write_text(_CHAT_MODELS_YAML, encoding="utf-8")
    (config_dir / "k.env").write_text("e2e-chat-key\n", encoding="utf-8")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cli = PtyCli(
        ["agent", "chat"],
        env={"SNOW_AGENT_CONFIG_DIR": str(config_dir)},
        cwd=workspace,
    )
    try:
        cli.wait_for("model: e2e-chat-model")
        assert cli.proc.poll() is None
    finally:
        cli.close_master()
    exit_code = cli.wait_exit(timeout=10.0)
    assert exit_code is not None, (
        f"the chat TUI kept running after the master closed; exit={cli.proc.poll()}"
    )
    cli.close()
