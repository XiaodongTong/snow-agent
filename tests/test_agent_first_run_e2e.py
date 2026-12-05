"""Interactive first-run and chat regression over the real CLI process.

Unit and pilot tests replace collaborators at their seams (fetch, session
factory); these tests compose the real chain instead: ``python -m
snow_agent agent chat`` under a pseudo-terminal, the real catalog loader,
the real model discovery and the real save path. models.dev and one
OpenAI-protocol provider are played by a local HTTP server, so the chain
runs offline and deterministically. The covered chain is the one a new
user actually hits first: TTY check → setup wizard → catalog → provider
search-first ↑/↓ selection → split Base URL / masked API key steps →
endpoint model listing → direct model save → reload → chat screen with
resolved absolute workspace path, plus the catalog-unreachable error path
with a working Retry, the terminal-disconnect contract, and the chat input
contract driven as real terminal bytes: CR sends while Shift+Enter (Kitty
CSI 13;2u & XTerm modifyOtherKeys CSI 27;2;13~), Alt+Enter and ``\\`` +
enter insert newlines, Ctrl+J / raw LF neither inserts a newline nor
submits, bracketed paste stays one inert text insert, Chinese & mixed IME
commits (Kitty associated text CSI 13;...;<cp>u and same-read bursts) do
not submit prematurely while subsequent Enter submits verbatim, Esc does
not stop a running turn, and Ctrl+C stops / double Ctrl+C exits.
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
from collections.abc import Callable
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
        #: seconds to pause after every streamed chat chunk, so the events
        #: reach the TUI one event-loop pass apart like on a slow network
        self.chunk_pause = 0.0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - http.server API name
                if self.path.startswith("/v1/models"):
                    outer.models_requests += 1
                    payload = {
                        "object": "list",
                        "data": [
                            {"id": "glm-e2e-a"},
                            {"id": "glm-e2e-b"},
                            # A dated snapshot whose alias is also served, a
                            # catalog-unknown non-chat product and a model the
                            # endpoint gave a shutdown date: all three must be
                            # curated away before the wizard lists anything.
                            {"id": "glm-e2e-b-2025-01-15"},
                            {"id": "e2e-whisper-mini"},
                            {"id": "glm-e2e-c", "shutdown_date": "2099-06-01"},
                        ],
                    }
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
                try:
                    for payload in outer.chat_stream_chunks(body):
                        chunk(payload)
                        if outer.chunk_pause > 0:
                            self.wfile.flush()
                            time.sleep(outer.chunk_pause)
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

    def chat_stream_chunks(self, body: dict) -> list[str]:
        """SSE payloads of one chat completion; overridable for scripted turns.

        The default turn echoes the last user message back as the reply; the
        inline chat E2E overrides this with reasoning, tool calls and a final
        Markdown answer.
        """
        last_user = ""
        for message in reversed(body.get("messages", [])):
            if message.get("role") == "user":
                content = message.get("content", "")
                if isinstance(content, str):
                    last_user = content
                break
        chunks = [_sse_delta({"content": "echo: " + last_user}), _sse_delta({"content": " (done)"})]
        # the adapter only accepts the turn as complete when a chunk
        # carries a choice-level finish_reason, then [DONE] ends it
        chunks.append(_sse_delta({}, finish_reason="stop"))
        chunks.append("data: [DONE]\n\n")
        return chunks

    def catalog_document(self) -> dict:
        return {
            "minimax-cn": {
                "name": "MiniMax China (e2e)",
                "api": "https://api.minimaxi.com/anthropic",
                "env": ["MINIMAX_API_KEY"],
                "models": {
                    "MiniMax-M2.5": {"name": "MiniMax M2.5", "reasoning": False},
                },
            },
            "openai": {
                "name": "OpenAI",
                "npm": "@ai-sdk/openai",
                "env": ["OPENAI_API_KEY"],
                "doc": "https://platform.openai.com/docs",
                "models": {"gpt-e2e": {"name": "GPT E2E", "reasoning": False}},
            },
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
            },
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


def _foreground_tty_child(slave: int) -> Callable[[], None]:
    """Child-side setup that mirrors an interactive shell launch.

    The child becomes its session leader (like ``start_new_session``), then
    opens the slave by name so it acquires it as the controlling terminal
    and puts its own group in the foreground - that is what makes an ISIG
    ctrl+c byte on the master deliver SIGINT to the CLI's process group,
    the same way a real terminal interrupts a foreground command.
    """

    def setup() -> None:
        os.setsid()
        fd = os.open(os.ttyname(slave), os.O_RDWR)
        try:
            os.tcsetpgrp(fd, os.getpgrp())
        except OSError:
            pass
        os.close(fd)

    return setup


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

    ``foreground=True`` additionally gives the child the slave as its
    controlling terminal with its own group in the foreground, so an ISIG
    ctrl+c byte reaches the CLI as SIGINT — the way an interactive shell
    launches a foreground command. Without it the child never owns the
    tty, so a master close surfaces as plain read EOF (the disconnect
    contract) instead of a kernel hangup signal.
    """

    def __init__(
        self, args: list[str], *, env: dict[str, str], cwd: Path, foreground: bool = False
    ) -> None:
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
            # In foreground mode the preexec_fn does the setsid itself (it
            # must also open the tty to acquire it), so don't ask subprocess
            # for a second one - a second setsid would fail with EPERM.
            start_new_session=not foreground,
            preexec_fn=_foreground_tty_child(slave) if foreground else None,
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

    def raw_output(self) -> bytes:
        with self._buf_lock:
            return self._buf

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
        # Provider stage: filter input owns focus, ↑/↓ move highlight while
        # focus stays in the search box; root screen hides invalid Esc Back.
        cli.wait_for("Pick a model provider")
        cli.wait_for("Zhipu GLM (e2e)")
        assert "esc Back" not in cli.screen_text()
        time.sleep(0.4)  # settle: the filter input takes focus after refresh
        # Arrow down three times from Custom endpoint -> MiniMax China ->
        # OpenAI -> Zhipu GLM, without Tab or mouse, then Enter from the search box.
        _press(cli, _DOWN, _DOWN, _DOWN, _ENTER)

        # Step 1/2: Base URL with catalog-prefilled address; Enter advances to API key.
        cli.wait_for("Provider: Zhipu GLM (e2e)")
        cli.wait_for("Step 1/2")
        cli.wait_for(endpoints.base_url)
        time.sleep(0.4)
        _press(cli, _ENTER)

        # Step 2/2: masked API key; Enter immediately fetches models.
        cli.wait_for("Step 2/2")
        time.sleep(0.4)
        _press(cli, "e2e-key-1", _ENTER)

        # Model stage: single Enter on highlighted model immediately saves and
        # enters chat (no second Enter on a Save button). The endpoint's five
        # ids curate to two rows: the dated snapshot folds into its served
        # alias, the non-chat product word drops and the published shutdown
        # date marks its model deprecated.
        cli.wait_for("2 models (endpoint)")
        time.sleep(0.4)
        model_stage = cli.screen_text()
        assert "glm-e2e-b-2025-01-15" not in model_stage
        assert "glm-e2e-c" not in model_stage
        assert "whisper" not in model_stage
        time.sleep(0.4)
        _press(cli, _ENTER)

        # After save the CLI reloads the config and starts the chat screen with
        # the resolved absolute workspace path continuously visible.
        cli.wait_for("zhipu/glm-e2e-a")
        cli.wait_for("cwd ")
        assert "palette" not in cli.screen_text()
        assert str(workspace.resolve()) in "".join(cli.screen_text().splitlines())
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


def test_first_run_wizard_prefills_bundled_openai_endpoint(tmp_path: Path) -> None:
    """Stop before the API key: the bundled URL is a real endpoint the local server cannot see."""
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
        cli.wait_for("Pick a model provider")
        cli.wait_for("OpenAI (openai)")
        time.sleep(0.4)
        _press(cli, "openai", _ENTER)
        cli.wait_for("Provider: OpenAI (openai)")
        cli.wait_for("Step 1/2")
        cli.wait_for("https://api.openai.com/v1")
        assert "Step 2/2" not in cli.screen_text()
    finally:
        cli.close()
        endpoints.stop()

    assert endpoints.catalog_requests >= 1
    assert endpoints.models_requests == 0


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
    assert exit_code == 0, (
        f"the wizard did not exit cleanly after the master closed; exit={exit_code}"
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
        cli.wait_for("e2e-chat-model")
        assert cli.proc.poll() is None
    finally:
        cli.close_master()
    exit_code = cli.wait_exit(timeout=10.0)
    assert exit_code == 0, (
        f"the chat TUI did not exit cleanly after the master closed; exit={exit_code}"
    )
    cli.close()


# ---- chat interaction over real terminal bytes --------------------------------------


#: Control sequences the terminal really sends; sent as one write each so
#: the parser sees them whole. Our driver pushes Kitty disambiguate mode
#: (CSI >1u) on start so Shift+Enter / Alt+Enter report as CSI 13;<mod>u,
#: and also normalizes XTerm modifyOtherKeys (CSI 27;<mod>;13~).
_ESC = "\x1b"
_CTRL_C = "\x03"
_SHIFT_ENTER = "\x1b[13;2u"
_SHIFT_ENTER_MOD_OTHER = "\x1b[27;2;13~"
_ALT_ENTER = "\x1b[13;3u"
_KITTY_CTRL_J = "\x1b[106;5u"
_KITTY_IME_NIHAO = "\x1b[13;1;20320:22909u"
_PASTE_ON = "\x1b[200~"
_PASTE_OFF = "\x1b[201~"


def _chat_env(config_dir: Path, endpoints: LocalEndpoints) -> dict[str, str]:
    """A saved provider configuration that points at the fake endpoint."""
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "models.yaml").write_text(
        f"""\
default_model: e2e/e2e-chat-model
providers:
  - id: e2e
    protocol: openai
    base_url: {endpoints.base_url}
    api_key_file: k.env
    models:
      - id: e2e-chat-model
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


def _wait_reply(cli: PtyCli, expected_reply: str, *, timeout: float = 30.0) -> None:
    """Wait until the echoed reply appears on screen and status returns ready."""
    cli.wait_for(expected_reply, timeout=timeout)
    time.sleep(0.3)


def _last_user_content(endpoints: LocalEndpoints) -> str:
    body = endpoints.chat_requests[-1]
    for message in reversed(body.get("messages", [])):
        if message.get("role") == "user":
            content = message.get("content", "")
            assert isinstance(content, str)
            return content
    raise AssertionError(f"no user message in the request: {body}")


def test_chat_pty_sends_once_newlines_continuation_ime_and_paste(tmp_path: Path) -> None:
    """Real terminal bytes: CR send, Shift+Enter/modifyOtherKeys, LF/Ctrl+J off, IME, paste."""
    endpoints = LocalEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cli = PtyCli(["agent", "chat"], env=_chat_env(config_dir, endpoints), cwd=workspace)
    try:
        cli.wait_for("ready")
        # Driver pushes Kitty flag 1 (disambiguate) rather than flag 25 (REPORT_ALL_KEYS)
        raw = cli.raw_output()
        assert b"\x1b[>1u" in raw
        assert b"\x1b[>25u" not in raw

        # 1. Plain ASCII Enter sends once; no changed-files line is printed without changes
        _press(cli, "hello", _ENTER)
        _wait_chat_requests(endpoints, 1)
        _wait_reply(cli, "echo: hello (done)")
        assert len(endpoints.chat_requests) == 1
        body = endpoints.chat_requests[0]
        assert body["model"] == "e2e-chat-model"
        assert body["stream"] is True
        assert _last_user_content(endpoints) == "hello"
        assert "no files changed" not in cli.screen_text()
        assert "files:" not in cli.screen_text()

        # 2. Raw LF (\n) and Kitty Ctrl+J neither send nor insert a newline
        _press(cli, "a", "\n", _KITTY_CTRL_J, "b")
        time.sleep(0.3)
        assert len(endpoints.chat_requests) == 1  # raw LF must NOT submit
        _press(cli, _ENTER)
        _wait_chat_requests(endpoints, 2)
        _wait_reply(cli, "echo: ab (done)")
        assert _last_user_content(endpoints) == "ab"

        # 3. Shift+Enter (Kitty CSI 13;2u & XTerm modifyOtherKeys CSI 27;2;13~) and Alt+Enter
        _press(cli, "c", _SHIFT_ENTER, "d", _SHIFT_ENTER_MOD_OTHER, "e", _ALT_ENTER, "f", _ENTER)
        _wait_chat_requests(endpoints, 3)
        _wait_reply(cli, "echo: c")
        assert _last_user_content(endpoints) == "c\nd\ne\nf"

        # 4. \ + enter continues the line, removing the trailing backslash
        _press(cli, "e \\", _ENTER, "f", _ENTER)
        _wait_chat_requests(endpoints, 4)
        # the streamed reply "echo: e \nf (done)" prints as two transcript
        # lines; the draft content itself is asserted on the request body
        _wait_reply(cli, "echo: e")
        assert _last_user_content(endpoints) == "e \nf"

        # 5. Chinese and mixed Chinese+English normal commit then separate Enter submits cleanly
        _press(cli, "你好 world", _ENTER)
        _wait_chat_requests(endpoints, 5)
        _wait_reply(cli, "echo: 你好 world (done)")
        assert _last_user_content(endpoints) == "你好 world"

        # 6. Kitty Enter with associated Chinese IME text inserts text WITHOUT submitting;
        #    subsequent Enter sends the composed message.
        _press(cli, _KITTY_IME_NIHAO)
        time.sleep(0.4)
        assert len(endpoints.chat_requests) == 5  # IME selection did NOT submit
        _press(cli, "世界", _ENTER)
        _wait_chat_requests(endpoints, 6)
        _wait_reply(cli, "echo: 你好世界 (done)")
        assert _last_user_content(endpoints) == "你好世界"

        # 7. Same-read IME commit + leaked CR (Chinese & mixed): inserts text WITHOUT submitting;
        #    next standalone Enter sends it verbatim.
        cli.send("中文选词\r")
        time.sleep(0.5)
        assert len(endpoints.chat_requests) == 6  # leaked CR in same read did NOT submit
        cli.send(" mixed\x1b[13u")
        time.sleep(0.5)
        assert len(endpoints.chat_requests) == 6
        _press(cli, _ENTER)
        _wait_chat_requests(endpoints, 7)
        _wait_reply(cli, "echo: 中文选词 mixed (done)")
        assert _last_user_content(endpoints) == "中文选词 mixed"

        # 8. Bracketed paste: multiline code with Chinese & /help stays inert until explicit Enter
        pasted = "run:\n    print('你好')\n/help"
        cli.send(_PASTE_ON + pasted + _PASTE_OFF)
        time.sleep(0.6)  # settle: one paste insert, no submit
        assert len(endpoints.chat_requests) == 7
        assert "commands:" not in cli.screen_text()  # /help was not executed
        assert "print('你好')" in cli.screen_text()
        _press(cli, _ENTER)
        _wait_chat_requests(endpoints, 8)
        _wait_reply(cli, "(done)")
        assert len(endpoints.chat_requests) == 8
        assert _last_user_content(endpoints) == pasted
        assert "no files changed" not in cli.screen_text()
        assert "files:" not in cli.screen_text()
    finally:
        cli.close()
        endpoints.stop()


def test_chat_pty_ctrl_c_stops_esc_does_not_and_double_ctrl_c_exits(tmp_path: Path) -> None:
    """Esc does not stop a running turn; 1st Ctrl+C stops + prompts; 2nd Ctrl+C exits."""
    endpoints = LocalEndpoints()
    endpoints.first_token_delay = 2.0
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cli = PtyCli(["agent", "chat"], env=_chat_env(config_dir, endpoints), cwd=workspace)
    try:
        cli.wait_for("ready")

        _press(cli, "hi", _ENTER)
        cli.wait_for("thinking…")
        assert "esc stops" not in cli.screen_text()
        time.sleep(0.3)
        # Esc must NOT cancel the running turn
        _press(cli, _ESC)
        time.sleep(0.3)
        assert "turn cancelled." not in cli.screen_text()

        # First Ctrl+C stops the turn and displays exit prompt
        _press(cli, _CTRL_C)
        cli.wait_for("再按一次 Ctrl+C 退出")
        cli.wait_for("turn cancelled.")
        assert len(endpoints.chat_requests) == 1
        assert "no files changed" not in cli.screen_text()
        assert "files:" not in cli.screen_text()

        # Typing cancels the exit confirmation and recovers for another turn
        endpoints.first_token_delay = 0.0
        _press(cli, "again", _ENTER)
        _wait_chat_requests(endpoints, 2)
        _wait_reply(cli, "echo: again (done)")
        assert _last_user_content(endpoints) == "again"

        # With a non-empty draft, TWO consecutive Ctrl+C presses exit cleanly
        _press(cli, "unsent draft", gap=0.3)
        _press(cli, _CTRL_C, gap=0.3)
        cli.wait_for("再按一次 Ctrl+C 退出")
        assert cli.proc.poll() is None
        _press(cli, _CTRL_C, gap=0.2)
        exit_code = cli.wait_exit(timeout=10.0)
        assert exit_code == 0
    finally:
        cli.close()
        endpoints.stop()


def test_bare_launch_in_git_subdir_and_explicit_cwd_display_actual_workspace(
    tmp_path: Path,
) -> None:
    """Bare snow-agent uses startup cwd even inside a Git subdir; --cwd overrides it."""
    repo = tmp_path / "repo"
    subdir = repo / "packages" / "nested-subdir"
    subdir.mkdir(parents=True)
    # Minimal .git marker so subdir is inside a Git repository
    (repo / ".git").mkdir()

    other_dir = tmp_path / "explicit-target"
    other_dir.mkdir()

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "models.yaml").write_text(_CHAT_MODELS_YAML, encoding="utf-8")
    (config_dir / "k.env").write_text("e2e-chat-key\n", encoding="utf-8")

    # 1. Bare invocation inside Git subdirectory -> workspace is subdir (not repo root)
    cli_bare = PtyCli(
        [],
        env={"SNOW_AGENT_CONFIG_DIR": str(config_dir)},
        cwd=subdir,
    )
    try:
        cli_bare.wait_for("e2e-chat-model")
        cli_bare.wait_for("nested-subdir")
        unwrapped = "".join(cli_bare.screen_text().splitlines())
        assert str(subdir.resolve()) in unwrapped
    finally:
        cli_bare.close()

    # 2. Explicit --cwd overrides startup directory
    cli_explicit = PtyCli(
        ["agent", "chat", "--cwd", str(other_dir)],
        env={"SNOW_AGENT_CONFIG_DIR": str(config_dir)},
        cwd=subdir,
    )
    try:
        cli_explicit.wait_for("e2e-chat-model")
        cli_explicit.wait_for("explicit-target")
        unwrapped_explicit = "".join(cli_explicit.screen_text().splitlines())
        assert str(other_dir.resolve()) in unwrapped_explicit
    finally:
        cli_explicit.close()
