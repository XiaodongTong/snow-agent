"""Interactive first-run and chat regression over the real CLI process.

Unit and pilot tests replace collaborators at their seams (fetch, session
factory); these tests compose the real chain instead: ``python -m
snow_agent agent chat`` under a pseudo-terminal, the real catalog loader,
the real model discovery and the real save path. models.dev and one
OpenAI-protocol provider are played by a local HTTP server, so the chain
runs offline and deterministically. The covered chain is the one a new
user actually hits first: TTY check → setup wizard → instant curated
provider page → filter-first selection of a catalog provider → split Base
URL / masked API key steps → endpoint model listing → thinking-intensity
step → direct model save → reload → chat screen with resolved absolute
workspace path, plus the catalog-unreachable path leaving the curated
wizard usable, the terminal-disconnect contract, and the chat input
contract driven as real terminal bytes: CR sends while Shift+Enter (Kitty
CSI 13;2u & XTerm modifyOtherKeys CSI 27;2;13~), ESC+CR, Alt+Enter, Ctrl+J /
raw LF and ``\\`` + enter insert newlines, the driver raises Kitty flag 1
together with xterm modifyOtherKeys level 2, bracketed paste stays one inert
text insert, Chinese & mixed IME
commits (Kitty associated text CSI 13;...;<cp>u and same-read bursts) do
not submit prematurely while subsequent Enter submits verbatim, Esc does
not stop a running turn, and Ctrl+C stops / double Ctrl+C exits.
"""

from __future__ import annotations

import json
import os
import re
import select
import signal
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

if os.name == "posix":
    import fcntl
    import pty
    import termios

pytestmark = [
    pytest.mark.e2e,
]

#: Strips cursor/mode escape sequences so screen assertions see plain text.
_CSI_RE = re.compile(
    r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b\][^\x07]*(?:\x07|\x1b\\)|\x1b[()][A-Za-z0-9]|\x1b[=>]|\r"
)

_DOWN = "\x1b[B"
_ENTER = "\r"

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
                error = outer.chat_error()
                if error is not None:
                    status, headers, payload = error
                    self._reply(status, json.dumps(payload).encode(), headers=headers)
                    return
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

            def _reply(
                self, status: int, body: bytes, *, headers: dict[str, str] | None = None
            ) -> None:
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self._thread.start()

    def chat_error(self) -> tuple[int, dict[str, str], dict] | None:
        """Optionally reject the recorded chat request before starting its stream."""
        return None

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

    ``command`` replaces the ``python -m snow_agent`` argv, e.g. with a login
    shell that then launches the CLI the way a user does.
    """

    def __init__(
        self,
        args: list[str],
        *,
        env: dict[str, str],
        cwd: Path,
        foreground: bool = False,
        command: list[str] | None = None,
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
        self._output = threading.Condition()
        self._reader_done = threading.Event()
        self.proc = subprocess.Popen(
            command if command is not None else [sys.executable, "-m", "snow_agent", *args],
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
            with self._output:
                self._buf += chunk
                self._output.notify_all()
        with self._output:
            self._reader_done.set()
            self._output.notify_all()

    def send(self, keys: str) -> None:
        if self._master is None:
            raise AssertionError("the PTY master is already closed")
        os.write(self._master, keys.encode("utf-8"))

    def raw_output(self) -> bytes:
        with self._output:
            return self._buf

    def screen_text(self, *, after: int = 0) -> str:
        raw = self.raw_output()[after:].decode("utf-8", "replace")
        plain = _CSI_RE.sub("", raw)
        return "\n".join(line.strip() for line in plain.splitlines() if line.strip())

    def wait_for(
        self, needle: str | re.Pattern[str], *, after: int = 0, timeout: float = 45.0
    ) -> str:
        deadline = time.monotonic() + timeout
        with self._output:
            while True:
                screen = self.screen_text(after=after)
                match = needle in screen if isinstance(needle, str) else needle.search(screen)
                if match:
                    return screen
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self._reader_done.is_set():
                    break
                self._output.wait(remaining)
        raise AssertionError(
            f"expected {needle!r} on screen within {timeout}s;"
            f" exit={self.proc.poll()}; screen was:\n{screen}"
        )

    def send_and_wait(self, keys: str, needle: str | re.Pattern[str]) -> None:
        before = len(self.raw_output())
        self.send(keys)
        self.wait_for(needle, after=before, timeout=10.0)

    def wait_for_raw(self, pattern: re.Pattern[bytes], *, after: int = 0) -> None:
        with self._output:
            found = self._output.wait_for(
                lambda: pattern.search(self._buf, after) or self._reader_done.is_set(), timeout=10
            )
            assert found and pattern.search(self._buf, after), (
                f"expected {pattern.pattern!r}; exit={self.proc.poll()}; screen was:\n"
                f"{self.screen_text(after=after)}"
            )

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


def _key_caret(cell: str, *, prefix: str = "") -> re.Pattern[bytes]:
    """Match the key caret's reverse video with distinct ink and background."""
    color = rb"(?:5;[0-9]+|2;[0-9]+;[0-9]+;[0-9]+)"
    return re.compile(
        re.escape(prefix.encode())
        + rb"(?:\x1b\[0m)?\x1b\[(?:[0-9]+;)*7;38;(?P<ink>" + color + rb");"
        + rb"(?:4[0-7]|48;(?!(?P=ink)m)" + color + rb")m" + re.escape(cell.encode())
    )


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY")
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
        # Provider stage: the bundled curated page renders before models.dev
        # answers; the filter input owns focus and the root screen hides
        # invalid Esc Back.
        cli.wait_for("Select a model provider")
        cli.wait_for("DeepSeek")
        assert "esc back" not in cli.screen_text()
        time.sleep(0.4)  # settle: the filter input takes focus after refresh
        # Filter to the zhipu rows; the loaded catalog appends the extended
        # zhipu row (the one pointing at this server) under its own header.
        _press(cli, "zhipu")
        cli.wait_for("More from models.dev")
        # Arrow down twice past the disabled header -> extended zhipu row,
        # without Tab or mouse, then Enter from the search box.
        _press(cli, _DOWN, _DOWN, _ENTER)

        # Step 1/2: Base URL with catalog-prefilled address; Enter advances to API key.
        cli.wait_for("Zhipu GLM (e2e) · zhipu")
        cli.wait_for("Step 1/2")
        cli.wait_for(endpoints.base_url)
        time.sleep(0.4)
        _press(cli, _ENTER)

        # Step 2/2: masked API key; Enter immediately fetches models.
        cli.wait_for("Step 2/2")
        cli.wait_for_raw(_key_caret("A"))
        before = len(cli.raw_output())
        cli.send("\x1b[200~e2e-key-1\x1b[201~")
        cli.wait_for_raw(_key_caret(" ", prefix="•" * len("e2e-key-1")), after=before)
        _press(cli, _ENTER)

        # Model stage: single Enter on highlighted model moves to the
        # thinking step. The endpoint's five ids curate to two rows: the
        # dated snapshot folds into its served alias, the non-chat product
        # word drops and the published shutdown date marks its model
        # deprecated.
        cli.wait_for("2 models (endpoint)")
        time.sleep(0.4)
        model_stage = cli.screen_text()
        assert "glm-e2e-b-2025-01-15" not in model_stage
        assert "glm-e2e-c" not in model_stage
        assert "whisper" not in model_stage
        time.sleep(0.4)
        _press(cli, _ENTER)  # glm-e2e-a offers thinking levels
        cli.wait_for("Thinking intensity")
        time.sleep(0.4)
        _press(cli, _ENTER)  # the preselected default (low: no medium offered)

        # The saved model opens the banner, named with the intensity chosen
        # on the thinking step; the workspace is in the context row.
        cli.wait_for("glm-e2e-a · low")
        assert "zhipu/" not in cli.screen_text()  # no provider in either row
        cli.wait_for("/workspace")
        assert "palette" not in cli.screen_text()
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
    assert config.saved_thinking is not None and config.saved_thinking.value == "low"
    assert read_api_key(config.entries[0]) == "e2e-key-1"
    assert config.entries[0].reasoning is True
    assert config.entries[0].reasoning_options == ({"type": "effort", "values": ["low", "high"]},)
    # The real catalog loader cached its copy inside the config directory.
    assert (config_dir / "provider-catalog.json").is_file()


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY")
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
        # The curated OpenAI row renders before models.dev answers.
        cli.wait_for("Select a model provider")
        time.sleep(0.4)
        _press(cli, "openai")
        cli.wait_for("OpenAI")
        _press(cli, _ENTER)
        cli.wait_for("OpenAI · openai")
        cli.wait_for("Step 1/2")
        cli.wait_for("https://api.openai.com/v1")
        assert "Step 2/2" not in cli.screen_text()
    finally:
        cli.close()
        endpoints.stop()

    assert endpoints.catalog_requests >= 1
    assert endpoints.models_requests == 0


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY")
def test_first_run_catalog_failure_keeps_curated_wizard_usable(tmp_path: Path) -> None:
    """models.dev returning 503 never blocks the wizard: the curated page
    renders immediately, shows no error and no Retry, and stays interactive."""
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
        cli.wait_for("Select a model provider")
        cli.wait_for("DeepSeek")  # curated rows, no loading stage
        assert cli.proc.poll() is None  # the wizard survives the failure
        time.sleep(0.4)  # give a failing loader time to be reported
        screen = cli.screen_text()
        assert "Retry" not in screen
        assert "provider_catalog_unavailable" not in screen

        # The page stays interactive while models.dev is unreachable.
        _press(cli, "deepseek")
        cli.wait_for("❯ DeepSeek")
        assert "Step 1/2" not in cli.screen_text()
        assert endpoints.catalog_requests >= 1  # models.dev was asked, in the background
    finally:
        cli.close()
        endpoints.stop()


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


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY")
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
        cli.wait_for("Snow Agent setup")
        assert cli.proc.poll() is None
    finally:
        endpoints.stop()
    cli.close_master()
    exit_code = cli.wait_exit(timeout=10.0)
    assert exit_code == 0, (
        f"the wizard did not exit cleanly after the master closed; exit={exit_code}"
    )
    cli.close()


# ---- chat interaction over real terminal bytes --------------------------------------


#: Control sequences the terminal really sends; sent as one write each so
#: the parser sees them whole. Our driver pushes Kitty disambiguate mode
#: (CSI >1u) with xterm modifyOtherKeys level 2 (CSI >4;2m) on start so
#: Shift+Enter / Alt+Enter report as CSI 13;<mod>u, or as CSI 27;<mod>;13~
#: through tmux, which ignores the Kitty push.
_ESC = "\x1b"
_CTRL_C = "\x03"
_SHIFT_ENTER = "\x1b[13;2u"
_SHIFT_ENTER_MOD_OTHER = "\x1b[27;2;13~"
_ALT_ENTER = "\x1b[13;3u"
_META_RETURN = "\x1b\r"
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
    """Wait until the echoed reply appears on screen, then let the turn settle."""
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


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY")
def test_chat_pty_sends_once_newlines_continuation_ime_and_paste(tmp_path: Path) -> None:
    """Real terminal bytes: CR send, every newline key, IME, paste."""
    endpoints = LocalEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cli = PtyCli(["agent", "chat"], env=_chat_env(config_dir, endpoints), cwd=workspace)

    def submit(expected: str, count: int) -> str:
        assert len(endpoints.chat_requests) == count - 1
        reply_line = "echo: " + expected.splitlines()[0].rstrip()
        ready = re.compile(
            rf"(?ms)^{re.escape(reply_line)}.*?\(done\).*?^─+\n[^\n]*/workspace[^\n]*e2e-chat-model"
        )
        after = len(cli.raw_output())
        cli.send(_ENTER)
        screen = cli.wait_for(ready, after=after, timeout=15)
        assert len(endpoints.chat_requests) == count
        assert _last_user_content(endpoints) == expected
        return screen

    try:
        cli.wait_for("❯ Message Snow")
        raw = cli.raw_output()
        assert b"\x1b[>1u" in raw
        assert b"\x1b[>25u" not in raw
        assert b"\x1b[>4;2m" in raw

        cli.send_and_wait("hello", "❯ hello")
        assert "echo: hello (done)" in submit("hello", 1)
        body = endpoints.chat_requests[0]
        assert body["model"] == "e2e-chat-model"
        assert body["stream"] is True

        # Raw LF (tmux without extended keys) and Kitty Ctrl+J each insert a
        # newline and keep the draft unsent.
        cli.send_and_wait("a\n" + _KITTY_CTRL_J + "tail", "tail")
        submit("a\n\ntail", 2)

        # Each modified Enter inserts one line break and keeps the draft unsent.
        cli.send_and_wait(
            f"c{_SHIFT_ENTER}d{_SHIFT_ENTER_MOD_OTHER}e{_ALT_ENTER}f{_META_RETURN}last line",
            "last line",
        )
        submit("c\nd\ne\nf\nlast line", 3)

        # A trailing backslash continues the draft when Enter is pressed.
        cli.send_and_wait("continue \\", "❯ continue \\")
        cli.send_and_wait(_ENTER, re.compile(r"(?m)^❯ continue$"))
        cli.send_and_wait("next line", "next line")
        submit("continue \nnext line", 4)

        cli.send_and_wait("你好 world", "❯ 你好 world")
        assert "echo: 你好 world (done)" in submit("你好 world", 5)

        # IME commits insert text and leave the draft unsent.
        cli.send_and_wait(_KITTY_IME_NIHAO, "❯ 你好")
        assert len(endpoints.chat_requests) == 5
        cli.send_and_wait("世界", "❯ 你好世界")
        submit("你好世界", 6)

        cli.send_and_wait("中文选词\r", "❯ 中文选词")
        assert len(endpoints.chat_requests) == 6
        cli.send_and_wait(" mixed\x1b[13u", "❯ 中文选词 mixed")
        submit("中文选词 mixed", 7)

        pasted = "run:\n    print('你好')\n/help"
        cli.send_and_wait(_PASTE_ON + pasted + _PASTE_OFF, "/help")
        assert "commands:" not in cli.screen_text()
        assert "print('你好')" in cli.screen_text()
        submit(pasted, 8)
        assert "no files changed" not in cli.screen_text()
        assert "Changed " not in cli.screen_text()

        # Tab expands a skill name fragment without submitting the draft.
        cli.send_and_wait("/crea", "› /skill-creator")
        cli.send_and_wait("\t", "❯ /skill-creator")
        assert len(endpoints.chat_requests) == 8
    finally:
        cli.close()
        endpoints.stop()


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY")
def test_chat_pty_ctrl_c_stops_esc_does_not_and_double_ctrl_c_exits(tmp_path: Path) -> None:
    """Esc does not stop a running turn; 1st Ctrl+C stops + prompts; 2nd Ctrl+C exits."""
    endpoints = LocalEndpoints()
    endpoints.first_token_delay = 2.0
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cli = PtyCli(["agent", "chat"], env=_chat_env(config_dir, endpoints), cwd=workspace)
    try:
        cli.wait_for("/workspace")

        _press(cli, "hi", _ENTER)
        cli.wait_for("running… · ctrl+c stop")
        assert "esc stops" not in cli.screen_text()
        time.sleep(0.3)
        # Esc must NOT cancel the running turn
        _press(cli, _ESC)
        time.sleep(0.3)
        assert "turn cancelled." not in cli.screen_text()

        # First Ctrl+C stops the turn and displays exit prompt
        _press(cli, _CTRL_C)
        cli.wait_for("Turn stopped · ctrl+c again to quit")
        cli.wait_for("turn cancelled.")
        assert len(endpoints.chat_requests) == 1
        assert "no files changed" not in cli.screen_text()
        assert "Changed " not in cli.screen_text()

        # Typing cancels the exit confirmation and recovers for another turn
        endpoints.first_token_delay = 0.0
        _press(cli, "again", _ENTER)
        _wait_chat_requests(endpoints, 2)
        _wait_reply(cli, "echo: again (done)")
        assert _last_user_content(endpoints) == "again"

        # With a non-empty draft, TWO consecutive Ctrl+C presses exit cleanly
        _press(cli, "unsent draft", gap=0.3)
        _press(cli, _CTRL_C, gap=0.3)
        cli.wait_for("Press ctrl+c again to quit.")
        assert cli.proc.poll() is None
        _press(cli, _CTRL_C, gap=0.2)
        exit_code = cli.wait_exit(timeout=10.0)
        assert exit_code == 0
    finally:
        cli.close()
        endpoints.stop()


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY")
def test_bare_launch_in_git_subdir_and_explicit_cwd_display_actual_workspace(
    tmp_path: Path,
) -> None:
    """Bare snow-agent uses startup cwd even inside a Git subdir; --cwd overrides it."""
    repo = tmp_path / "repo"
    subdir = repo / "packages" / "nested-subdir"
    subdir.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "work", str(repo)], check=True)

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
        cli_bare.wait_for("/nested-subdir (work)")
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
        cli_explicit.wait_for("/explicit-target")
        assert "(work)" not in cli_explicit.screen_text()
    finally:
        cli_explicit.close()
