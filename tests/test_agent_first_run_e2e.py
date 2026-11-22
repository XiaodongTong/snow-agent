"""Interactive first-run and chat regression over the real CLI process.

Unit and pilot tests replace collaborators at their seams (fetch, session
factory); these tests compose the real chain instead: ``python -m
snow_agent agent chat`` under a pseudo-terminal, the real catalog loader,
the real model discovery and the real save path. models.dev and one
OpenAI-protocol provider are played by a local HTTP server, so the chain
runs offline and deterministically. The covered chain is the one a new
user actually hits first: TTY check → setup wizard → catalog → provider →
credentials → endpoint model listing → save models.yaml → reload → chat
screen, plus the catalog-unreachable error path with a working Retry, the
terminal-disconnect contract: closing the PTY master ends both the wizard
and the chat process by themselves instead of leaving a 100% CPU orphan
behind, and the chat input contract driven as real terminal bytes: CR
sends while LF (ctrl+j) and the reported shift+enter / alt+enter insert
newlines, backslash + enter continues the line, bracketed paste stays one
inert text insert, and esc stops a turn that is waiting for its first
token.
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

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(os.name != "posix", reason="the PTY harness is POSIX-only"),
]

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


def _sse_delta(delta: dict, finish_reason: str | None = None) -> str:
    """One OpenAI-protocol SSE chunk with delta fields and a choice-level finish."""
    return (
        "data: "
        + json.dumps(
            {
                "id": "chatcmpl-e2e",
                "object": "chat.completion.chunk",
                "choices": [
                    {"index": 0, "delta": delta, "finish_reason": finish_reason}
                ],
            }
        )
        + "\n\n"
    )


class LocalEndpoints:
    """Offline stand-in for models.dev and one OpenAI-protocol provider.

    The catalog document advertises exactly one provider whose API base
    points back at this server, so the same port serves ``/api.json``,
    ``/v1/models`` and a streaming ``/v1/chat/completions`` stand-in for the
    chat turn that echoes the last user message back as the reply.
    ``catalog_broken`` flips the catalog route to HTTP 503 to exercise the
    unreachable-catalog path; ``first_token_delay`` holds the chat stream
    before its first chunk so the stop states can be driven.
    """

    def __init__(self) -> None:
        self.catalog_broken = False
        self.catalog_requests = 0
        self.models_requests = 0
        #: parsed request bodies of /v1/chat/completions, in order
        self.chat_requests: list[dict] = []
        #: seconds to sleep before the first streamed chat chunk
        self.first_token_delay = 0.0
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

            def do_POST(self) -> None:  # noqa: N802 - http.server API name
                if not self.path.startswith("/v1/chat/completions"):
                    self._reply(404, b"no route")
                    return
                length = int(self.headers.get("content-length", "0"))
                body = json.loads(self.rfile.read(length) or b"{}")
                outer.chat_requests.append(body)
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.send_header("transfer-encoding", "chunked")
                self.end_headers()

                def chunk(payload: str) -> None:
                    self.wfile.write(f"{len(payload):x}\r\n".encode("ascii"))
                    self.wfile.write(payload.encode("utf-8"))
                    self.wfile.write(b"\r\n")

                if outer.first_token_delay > 0:
                    time.sleep(outer.first_token_delay)
                last_user = ""
                for message in reversed(body.get("messages", [])):
                    if message.get("role") == "user":
                        content = message.get("content", "")
                        if isinstance(content, str):
                            last_user = content
                        break
                try:
                    for text in ("echo: " + last_user, " (done)"):
                        chunk(_sse_delta({"content": text}))
                    # the adapter only accepts the turn as complete when a chunk
                    # carries a choice-level finish_reason, then [DONE] ends it
                    chunk(_sse_delta({}, finish_reason="stop"))
                    chunk("data: [DONE]\n\n")
                    self.wfile.write(b"0\r\n\r\n")
                except (BrokenPipeError, ConnectionResetError):
                    return  # the client cancelled mid-stream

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
    requests cannot be hijacked by a system proxy; a daemon reader thread
    drains the master continuously, like a real terminal would — a TUI
    blocked on a full PTY output buffer would otherwise stall its whole
    event loop (render and input) and the test would deadlock. The pattern
    check runs against the accumulated buffer every loop turn, not only
    after fresh output (a quiet TUI keeps rendering nothing while staying
    healthy).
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
        self._buf_lock = threading.Lock()
        self._reader_done = threading.Event()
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
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _read_loop(self) -> None:
        while True:
            master = self._master
            if master is None:
                break
            try:
                ready, _, _ = select.select([master], [], [], 0.1)
                if not ready:
                    continue
                chunk = os.read(master, 65536)
            except OSError:
                break
            if not chunk:
                break
            with self._buf_lock:
                self._buf += chunk
        self._reader_done.set()

    def send(self, keys: str) -> None:
        if self._master is None:
            raise AssertionError("the PTY master is already closed")
        os.write(self._master, keys.encode("utf-8"))

    def screen_text(self) -> str:
        with self._buf_lock:
            raw = self._buf.decode("utf-8", "replace")
        plain = _CSI_RE.sub("", raw)
        return "\n".join(line.strip() for line in plain.splitlines() if line.strip())

    def wait_for(self, needle: str, *, timeout: float = 45.0) -> str:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and self.proc.poll() is None:
            if needle in self.screen_text():
                return self.screen_text()
            time.sleep(0.1)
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
        self._reader_done.wait(timeout=5)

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
        self._reader_done.wait(timeout=5)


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
        # Provider stage: one catalog provider behind "Custom endpoint"; the
        # filter input owns focus, typing filters and highlights the match.
        cli.wait_for("Pick a model provider")
        cli.wait_for("Zhipu GLM (e2e)")
        time.sleep(0.4)  # settle: the filter input takes focus after refresh
        _press(cli, "zhip", _ENTER)

        # Credentials stage with the catalog-prefilled base URL: enter on the
        # URL advances to the key field, the final field's enter fetches.
        cli.wait_for("Provider: Zhipu GLM (e2e)")
        cli.wait_for(endpoints.base_url)
        time.sleep(0.4)  # settle: focus moves to the base URL input
        _press(cli, _ENTER, "e2e-key-1", _ENTER)

        # Model stage: the live endpoint listing, enriched by catalog metadata;
        # the first model is highlighted, enter marks it as the default and
        # focuses Save, the second enter saves.
        cli.wait_for("2 models (endpoint)")
        time.sleep(0.4)  # settle: the model list takes focus after refresh
        _press(cli, _ENTER, _ENTER)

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


# ---- chat interaction over real terminal bytes --------------------------------------


#: Control sequences the terminal really sends; sent as one write each so
#: the parser sees them whole. Textual pushes kitty keyboard flags (CSI >25u)
#: on start, so capable terminals report the modifier keys as CSI 13;<mod>u;
#: the legacy ESC+CR spelling folds to plain enter and must not be claimed.
_ESC = "\x1b"
_SHIFT_ENTER = "\x1b[13;2u"
_ALT_ENTER = "\x1b[13;3u"
_PASTE_ON = "\x1b[200~"
_PASTE_OFF = "\x1b[201~"


def _chat_env(config_dir: Path, endpoints: LocalEndpoints) -> dict[str, str]:
    """A saved single-model configuration that points at the fake endpoint."""
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "models.yaml").write_text(
        f"""\
default_model: e2e-chat-model
models:
  - id: e2e-chat-model
    provider: e2e
    protocol: openai
    base_url: {endpoints.base_url}
    model: e2e-chat-model
    api_key_file: k.env
""",
        encoding="utf-8",
    )
    (config_dir / "k.env").write_text("e2e-chat-key\n", encoding="utf-8")
    return {"SNOW_AGENT_CONFIG_DIR": str(config_dir)}


def _wait_chat_requests(endpoints: LocalEndpoints, count: int, *, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if len(endpoints.chat_requests) >= count:
            return
        time.sleep(0.1)
    raise AssertionError(f"only {len(endpoints.chat_requests)} chat requests arrived; want {count}")


def _wait_turn_done(cli: PtyCli, done_count: int, *, timeout: float = 30.0) -> None:
    """Every finished or cancelled turn posts exactly one files note.

    The screen buffer accumulates, so counting the note is the reliable way
    to know how many turns have ended regardless of earlier output.
    """
    needle = "no files created"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and cli.proc.poll() is None:
        if cli.screen_text().count(needle) >= done_count:
            return
        time.sleep(0.1)
    raise AssertionError(f"turn count {done_count} not reached; screen was:\n{cli.screen_text()}")


def _last_user_content(endpoints: LocalEndpoints) -> str:
    body = endpoints.chat_requests[-1]
    for message in reversed(body.get("messages", [])):
        if message.get("role") == "user":
            content = message.get("content", "")
            assert isinstance(content, str)
            return content
    raise AssertionError(f"no user message in the request: {body}")


def test_chat_pty_sends_once_newlines_continuation_and_paste(tmp_path: Path) -> None:
    """Acceptance 1: real CR/LF, alt+enter, continuation and bracketed paste.

    ``hello`` + enter reaches the fake endpoint exactly once with the exact
    text; ctrl+j (LF), alt+enter (ESC CR) and ``\\`` + enter build multi-line
    drafts; a bracketed paste with an inner ``/help`` line is one inert
    insert that a single explicit enter submits verbatim.
    """
    endpoints = LocalEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cli = PtyCli(["agent", "chat"], env=_chat_env(config_dir, endpoints), cwd=workspace)
    try:
        cli.wait_for("ready - enter sends")

        # plain enter sends once
        _press(cli, "hello", _ENTER)
        _wait_chat_requests(endpoints, 1)
        _wait_turn_done(cli, 1)
        assert len(endpoints.chat_requests) == 1
        body = endpoints.chat_requests[0]
        assert body["model"] == "e2e-chat-model"
        assert body["stream"] is True
        assert _last_user_content(endpoints) == "hello"
        cli.wait_for("echo: hello (done)")

        # ctrl+j (LF) inserts a newline instead of sending
        _press(cli, "a", "\n", "b", _ENTER)
        _wait_chat_requests(endpoints, 2)
        _wait_turn_done(cli, 2)
        assert _last_user_content(endpoints) == "a\nb"

        # shift+enter and alt+enter as reported by the terminal: newline only
        _press(cli, "c", _SHIFT_ENTER, "d", _ALT_ENTER, "e", _ENTER)
        _wait_chat_requests(endpoints, 3)
        _wait_turn_done(cli, 3)
        assert _last_user_content(endpoints) == "c\nd\ne"

        # \ + enter continues the line, the trailing backslash is removed
        _press(cli, "e \\", _ENTER, "f", _ENTER)
        _wait_chat_requests(endpoints, 4)
        _wait_turn_done(cli, 4)
        assert _last_user_content(endpoints) == "e \nf"

        # bracketed paste: multiline code with an inner /help stays inert
        pasted = "run:\n    print('hi')\n/help"
        cli.send(_PASTE_ON + pasted + _PASTE_OFF)
        time.sleep(0.6)  # settle: one paste insert, no submit
        assert len(endpoints.chat_requests) == 4
        assert "commands:" not in cli.screen_text()  # /help was not executed
        assert "print('hi')" in cli.screen_text()  # the paste is visible text
        _press(cli, _ENTER)
        _wait_chat_requests(endpoints, 5)
        _wait_turn_done(cli, 5)
        assert len(endpoints.chat_requests) == 5  # one paste, one send
        assert _last_user_content(endpoints) == pasted  # kept verbatim
    finally:
        cli.close()
        endpoints.stop()


def test_chat_pty_esc_stops_first_token_wait_and_recovers(tmp_path: Path) -> None:
    """Acceptance 2: esc during the first-token wait stops and recovers."""
    endpoints = LocalEndpoints()
    endpoints.first_token_delay = 2.0
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cli = PtyCli(["agent", "chat"], env=_chat_env(config_dir, endpoints), cwd=workspace)
    try:
        cli.wait_for("ready - enter sends")

        _press(cli, "hi", _ENTER)
        cli.wait_for("waiting for the first token")
        time.sleep(0.3)  # settle: the stop request follows the running state
        _press(cli, _ESC)
        cli.wait_for("stopping")
        cli.wait_for("turn cancelled.")
        assert len(endpoints.chat_requests) == 1  # the request had gone out
        _wait_turn_done(cli, 1)

        # input is usable again; a new turn runs to completion
        _press(cli, "again", _ENTER)
        _wait_chat_requests(endpoints, 2)
        _wait_turn_done(cli, 2)
        assert _last_user_content(endpoints) == "again"
        cli.wait_for("echo: again (done)")
    finally:
        cli.close()
        endpoints.stop()
