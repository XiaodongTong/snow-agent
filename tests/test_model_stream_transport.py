"""Exercise SDK stream failures over loopback and their CLI and TUI delivery."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
import random
import shlex
import subprocess
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import anthropic
import httpx2
import pytest
from openai import APIConnectionError, AsyncOpenAI

from _platform_checks import shell_command
from _tls_harness import Chain, make_chain, remove_system_store, speak_tls
from snow_agent.cli.app import run_cli
from snow_agent.core import (
    model_anthropic,
    model_openai,
    model_openai_responses,
    tls_trust,
)
from snow_agent.core.agent_background import BackgroundNotification, format_background_notification
from snow_agent.core.agent_events import (
    BackgroundNotificationDelivered,
    ThinkingDelta,
    ToolCallStarted,
    TransportRetry,
    TurnCancelled,
    TurnFailed,
    TurnFinished,
)
from snow_agent.core.agent_events import (
    TextDelta as TurnTextDelta,
)
from snow_agent.core.agent_loop import AgentSession
from snow_agent.core.agent_models import ModelEntry
from snow_agent.core.agent_session_store import SessionStore
from snow_agent.core.agent_tools import WorkspaceTools
from snow_agent.core.agent_transport_retry import RETRY_DELAYS_S
from snow_agent.core.errors import SnowError
from snow_agent.core.logutil import get_logger
from snow_agent.core.model_adapter import build_adapter
from snow_agent.core.model_messages import (
    AssistantDone,
    StreamDone,
    TextDelta,
    neutral_user_message,
)
from snow_agent.core.model_transport import (
    _is_opencode_gateway,
    _map_provider_error,
    _resolve_headers,
)
from snow_agent.entrypoints.agent_tui.transcript import TranscriptWriter

_KEY = "test-secret-key-marker"
_QUERY = "test-secret-query-marker"
_BODY = "test-upstream-body-marker"
_USER = "test-user-message-marker"
_PKT_GAP = 6886
_GIT_ERROR = f"error: {_PKT_GAP} bytes of body are still expected"


class _QuietHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: object) -> None:
        pass

    def reply(self, status: int, content_type: str, body: bytes, *, missing: int = 0) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body) + missing))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True


@contextmanager
def _loopback(handler, chain: Chain | None = None):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        scheme = "http"
        if chain is not None:
            speak_tls(server, chain)
            scheme = "https"
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        thread.start()
        try:
            yield f"{scheme}://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def _sse(*events: dict) -> bytes:
    return b"".join(f"data: {json.dumps(event)}\n\n".encode() for event in events)


def _chat_chunk(delta: dict, finish: str | None = None) -> dict:
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


@contextmanager
def _model_endpoint(*replies: str | int, chain: Chain | None = None):
    requests: list[tuple[str, dict]] = []

    class Handler(_QuietHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, body))
            mode = replies[min(len(requests), len(replies)) - 1]
            if mode == "before_headers":
                self.close_connection = True
                return
            if isinstance(mode, int):
                error = {"message": _BODY}
                if mode == 529:
                    error["trace_id"] = _KEY  # Even an ID can contain a reflected credential.
                self.reply(
                    mode, "application/json", json.dumps({"error": error}).encode()
                )
                return

            if urlsplit(self.path).path.endswith("/responses"):
                delta = _sse({"type": "response.output_text.delta", "delta": "partial"})
                completed = _sse(
                    {"type": "response.completed", "response": {"status": "completed"}}
                )
            else:
                delta = _sse(_chat_chunk({"content": "partial"}))
                completed = _sse(_chat_chunk({}, "stop")) + b"data: [DONE]\n\n"
            if mode == "tool_then_truncated":
                # Fully formed arguments still belong to an incomplete assistant response.
                delta += _sse(
                    _chat_chunk(
                        {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_incomplete",
                                    "type": "function",
                                    "function": {
                                        "name": "Write",
                                        "arguments": '{"path":"unexpected.txt","content":"bad"}',
                                    },
                                }
                            ]
                        }
                    )
                )
            if mode == "complete":
                delta += completed
            if mode == "before_delta":
                delta = b""
            missing = 24 if mode in ("truncated", "before_delta", "tool_then_truncated") else 0
            self.reply(200, "text/event-stream", delta, missing=missing)

    with _loopback(Handler, chain) as url:
        yield f"{url}/v1", requests


def _entry(url: str) -> ModelEntry:
    return ModelEntry(
        id="local-model",
        model="local-model",
        provider="loopback",
        protocol="openai",
        base_url=url,
        api_key_path=Path("/unused-key-file"),
    )


@pytest.fixture(autouse=True)
def _loopback_bypasses_proxies(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")


@pytest.fixture
def info_logs(caplog):
    get_logger()
    with caplog.at_level(logging.INFO, logger="snow_agent"):
        yield


def _model_errors(stderr: str) -> list[dict]:
    return [
        json.loads(line.split("agent_model_error ", 1)[1])
        for line in stderr.splitlines()
        if "agent_model_error " in line
    ]


@pytest.mark.parametrize("wire_api", ["chat_completions", "responses"])
@pytest.mark.parametrize(
    ("mode", "code", "phase", "category", "status", "has_delta"),
    [
        ("truncated", "model_stream_interrupted", "read_stream", "remote_protocol", 200, True),
        ("eof", "model_stream_interrupted", "read_stream", "incomplete_stream", 200, True),
        ("before_headers", "model_request_failed", "create_stream", "remote_protocol", None, False),
        ("before_delta", "model_stream_interrupted", "read_stream", "remote_protocol", 200, False),
        ("complete", None, None, None, None, True),
        (400, "model_request_failed", "create_stream", "http_status", 400, False),
        (401, "model_auth_failed", "create_stream", "authentication", 401, False),
        (403, "model_auth_failed", "create_stream", "authentication", 403, False),
        (404, "model_request_failed", "create_stream", "http_status", 404, False),
        (429, "model_rate_limited", "create_stream", "rate", 429, False),
        (503, "model_request_failed", "create_stream", "http_status", 503, False),
        (529, "model_request_failed", "create_stream", "http_status", 529, False),
    ],
)
def test_openai_sdk_transport_phases(
    wire_api, mode, code, phase, category, status, has_delta, monkeypatch, capsys, info_logs
):
    events = []
    with _model_endpoint(mode) as (url, requests):
        if wire_api == "responses":
            monkeypatch.setattr(model_openai_responses, "responses_base_urls", lambda: (url,))
        adapter = build_adapter(_entry(url))

        async def consume() -> None:
            async for event in adapter.stream([neutral_user_message(_USER)], [], _KEY):
                events.append(event)

        if code is None:
            asyncio.run(consume())
            assert isinstance(events[-2], AssistantDone)
            assert isinstance(events[-1], StreamDone)
        else:
            with pytest.raises(SnowError) as error:
                asyncio.run(consume())
            assert error.value.code == code
            expect_transient = status == 529 or code == "model_stream_interrupted" or category in (
                "remote_protocol", "read_error", "connection",
            )
            assert bool(error.value.details.get("transient")) is expect_transient
            # A failure without an HTTP status names the exception behind it.
            assert error.value.details.get("cause") == (
                "RemoteProtocolError" if status is None else None
            )
            assert not any(isinstance(event, (AssistantDone, StreamDone)) for event in events)
            assert all(
                marker not in repr(error.value.to_dict()) for marker in (_KEY, _QUERY, _BODY)
            )
            if category == "remote_protocol":
                expected = (
                    "while reading the response stream"
                    if phase == "read_stream"
                    else "Could not establish a response"
                )
                assert expected in error.value.message
        assert len(requests) == 1
        route = "responses" if wire_api == "responses" else "chat/completions"
        assert urlsplit(requests[0][0]).path == f"/v1/{route}"

    assert any(isinstance(event, TextDelta) for event in events) is has_delta
    stderr = capsys.readouterr().err
    assert all(marker not in stderr for marker in (_KEY, _QUERY, _BODY, _USER))
    diagnostics = _model_errors(stderr)
    if code is None:
        assert diagnostics == []
    else:
        expected_fields = {
            "protocol": "openai",
            "provider": "loopback",
            "wire_api": wire_api,
            "phase": phase,
            "category": category,
            "code": code,
        }
        if status is not None:
            expected_fields["status_code"] = status
        else:
            # A failure without an HTTP status names the exception behind it.
            expected_fields["cause"] = "RemoteProtocolError"
        if status == 529:
            expected_fields["trace_fingerprint"] = hashlib.sha256(_KEY.encode()).hexdigest()[:16]
        assert diagnostics == [expected_fields]


@pytest.mark.parametrize("error_type", [httpx2.ReadError, httpx2.RemoteProtocolError])
@pytest.mark.parametrize("wrapped", [False, True])
def test_direct_and_explicit_sdk_causes_use_the_same_phase_mapping(
    error_type, wrapped, capsys, info_logs
):
    request = httpx2.Request("POST", f"http://127.0.0.1/v1?token={_QUERY}")
    error = error_type(_BODY, request=request)
    if wrapped:
        wrapper = APIConnectionError(message=_KEY, request=request)
        wrapper.__cause__ = error
        error = wrapper
    entry = _entry(str(request.url))
    for phase, code in (
        ("create_stream", "model_request_failed"),
        ("read_stream", "model_stream_interrupted"),
    ):
        failure = _map_provider_error(entry, error, wire_api="responses", phase=phase, stream=None)
        assert failure.code == code
        assert all(marker not in repr(failure.to_dict()) for marker in (_KEY, _QUERY, _BODY))
    stderr = capsys.readouterr().err
    assert len(_model_errors(stderr)) == 2
    assert all(marker not in stderr for marker in (_KEY, _QUERY, _BODY))


@pytest.fixture
def empty_trust_store(monkeypatch, tmp_path):
    """No system CA bundle and no installer bundle, as in a bare Linux container."""
    remove_system_store(monkeypatch, tmp_path)


async def _stream_all(adapter) -> list:
    return [event async for event in adapter.stream([neutral_user_message(_USER)], [], _KEY)]


def _adapter_for(wire_api: str, url: str, monkeypatch):
    if wire_api == "responses":
        monkeypatch.setattr(model_openai_responses, "responses_base_urls", lambda: (url,))
    return build_adapter(_entry(url))


_CERTIFICATE_DETAILS = {"model_id": "local-model", "provider": "loopback", "status_code": None}
_UNVERIFIED_CERTIFICATE = "presented a TLS certificate that could not be verified"


@pytest.mark.parametrize("wire_api", ["chat_completions", "responses"])
def test_untrusted_certificate_is_named_by_its_cause(
    wire_api, tmp_path, monkeypatch, capsys, info_logs
):
    """The endpoint's root is in no store: a certificate failure, not a connection blip."""
    with _model_endpoint(401, chain=make_chain(tmp_path / "chain")) as (url, requests):
        with pytest.raises(SnowError) as error:
            asyncio.run(_stream_all(_adapter_for(wire_api, url, monkeypatch)))
    failure = error.value
    assert failure.code == "model_certificate_verification_failed"
    assert failure.details.pop("cause") == "SSLCertVerificationError"
    assert isinstance(failure.details.pop("verify_code"), int)
    assert failure.details == _CERTIFICATE_DETAILS
    assert _UNVERIFIED_CERTIFICATE in failure.message
    assert any("SSL_CERT_FILE" in step and "ca-certificates" in step for step in failure.next_steps)
    assert requests == []
    diagnostics = _model_errors(capsys.readouterr().err)
    assert diagnostics == [{
        "protocol": "openai",
        "provider": "loopback",
        "wire_api": wire_api,
        "phase": "create_stream",
        "category": "certificate",
        "code": "model_certificate_verification_failed",
        "cause": "SSLCertVerificationError",
    }]


def test_an_untrusted_certificate_ends_the_turn_without_retries(
    tmp_path, snow_config, capsys, info_logs
):
    snow_config.mkdir(parents=True, exist_ok=True)
    (snow_config / "config.yaml").write_text(
        "agent:\n  transport_retry_timeout: 60s\n", encoding="utf-8"
    )
    with _model_endpoint(401, chain=make_chain(tmp_path / "chain")) as (url, requests):
        tools = WorkspaceTools(tmp_path)
        try:
            session = AgentSession(_entry(url), tools)

            async def run() -> list:
                return [event async for event in session.run_turn("task", _KEY)]

            events = asyncio.run(run())
        finally:
            tools.close()
    failure = events[-1]
    assert isinstance(failure, TurnFailed)
    assert failure.code == "model_certificate_verification_failed"
    # The same handshake fails the same way every time, so no retry is spent on it.
    assert not any(isinstance(event, TransportRetry) for event in events)
    details = dict(failure.details)
    assert details.pop("cause") == "SSLCertVerificationError"
    assert isinstance(details.pop("verify_code"), int)
    assert details == _CERTIFICATE_DETAILS
    assert "agent_transport_retry" not in capsys.readouterr().err
    assert requests == []


@pytest.mark.parametrize("wire_api", ["chat_completions", "responses"])
def test_bundled_roots_complete_the_handshake_without_a_system_store(
    wire_api, tmp_path, monkeypatch, empty_trust_store
):
    chain = make_chain(tmp_path / "chain")
    # The private root stands in for the Mozilla roots shipped with Snow.
    monkeypatch.setattr(tls_trust, "_bundled_roots", lambda: str(chain.root))
    with _model_endpoint("complete", chain=chain) as (url, requests):
        events = asyncio.run(_stream_all(_adapter_for(wire_api, url, monkeypatch)))
    assert isinstance(events[-2], AssistantDone)
    assert isinstance(events[-1], StreamDone)
    assert len(requests) == 1


def test_anthropic_client_trusts_the_bundled_roots_without_a_system_store(
    tmp_path, monkeypatch, empty_trust_store
):
    chain = make_chain(tmp_path / "chain")
    monkeypatch.setattr(tls_trust, "_bundled_roots", lambda: str(chain.root))
    with _model_endpoint(401, chain=chain) as (url, requests):
        client = model_anthropic._anthropic_sdk_client(url, _KEY)

        async def create() -> None:
            await client.messages.create(
                model="local-model", max_tokens=8,
                messages=[{"role": "user", "content": "hi"}],
            )

        with pytest.raises(anthropic.AuthenticationError) as error:
            asyncio.run(create())
        asyncio.run(client.close())
        failure = _map_provider_error(
            _entry(url), error.value, wire_api="messages", phase="create_stream", stream=None
        )
    # HTTP 401 is the endpoint's own answer: the handshake and the request went through.
    assert failure.code == "model_auth_failed"
    assert len(requests) == 1


def test_agent_run_json_names_an_untrusted_certificate(tmp_path, snow_config, capsys, info_logs):
    chain = make_chain(tmp_path / "chain")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = tmp_path / "models.yaml"
    (tmp_path / "key.txt").write_text(_KEY)
    with _model_endpoint(401, chain=chain) as (url, requests):
        config.write_text(
            f"models:\n"
            f"  - id: local-model\n    model: local-model\n    provider: loopback\n"
            f"    protocol: openai\n    base_url: {url}\n    api_key_file: key.txt\n"
        )
        code = run_cli(
            [
                "-p",
                "--config",
                str(config),
                "--cwd",
                str(workspace),
                _USER,
                "--json",
            ]
        )
    assert code == 1
    output = capsys.readouterr()
    error = json.loads(output.out)["error"]
    assert error["code"] == "model_certificate_verification_failed"
    assert _UNVERIFIED_CERTIFICATE in error["message"]
    assert any("SSL_CERT_FILE" in step for step in error["next_steps"])
    # The transport's own details travel with the envelope instead of being dropped.
    details = dict(error["details"])
    assert details.pop("cause") == "SSLCertVerificationError"
    assert isinstance(details.pop("verify_code"), int)
    sid = details.pop("session_id")
    assert sid.startswith("s-")
    assert details == {**_CERTIFICATE_DETAILS, "files": []}
    saved = SessionStore(snow_config).load_session(sid)
    assert saved.turn_count == saved.message_count == 0
    assert saved.unfinished.state == "failed"
    assert saved.unfinished.error_code == "model_certificate_verification_failed"
    assert saved.unfinished.request.user_text == _USER
    assert len(_model_errors(output.err)) == 1
    assert "agent_transport_retry" not in output.err
    assert requests == []
    assert all(marker not in str(output) for marker in (_KEY, _QUERY, _BODY, _USER))


@pytest.mark.parametrize(
    ("protocol", "reason", "wire_api"),
    [
        ("anthropic", "max_tokens", "messages"),
        ("openai", "length", "chat_completions"),
        ("openai", "max_output_tokens", "responses"),
    ],
)
def test_agent_run_json_exhausts_empty_continuations(
    tmp_path, snow_config, capsys, info_logs, monkeypatch, protocol, reason, wire_api,
):
    requests = []

    class Handler(_QuietHandler):
        def do_POST(self) -> None:
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            count = 32768 if len(requests) == 1 else 32000
            usage = {"output_tokens": count}
            if wire_api == "messages":
                events = (
                    {"type": "message_start", "message": {"role": "assistant", "content": []}},
                    {"type": "message_delta", "delta": {"stop_reason": reason}, "usage": usage},
                    {"type": "message_stop"},
                )
                frames = b"".join(
                    f"event: {event['type']}\n".encode() + _sse(event) for event in events
                )
            elif wire_api == "responses":
                frames = _sse({
                    "type": "response.incomplete",
                    "response": {"status": "incomplete", "usage": usage, "output": [],
                                 "incomplete_details": {"reason": reason}},
                })
            else:
                frames = _sse(
                    _chat_chunk({"reasoning_content": _BODY}, reason),
                    {"choices": [], "usage": {"completion_tokens": count}},
                ) + b"data: [DONE]\n\n"
            self.reply(200, "text/event-stream", frames)

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = tmp_path / "models.yaml"
    (tmp_path / "key.txt").write_text(_KEY)
    with _loopback(Handler) as url:
        if wire_api == "responses":
            monkeypatch.setattr(model_openai_responses, "responses_base_urls", lambda: {url})
        config.write_text(
            f"models:\n  - id: local-model\n    model: local-model\n    provider: loopback\n"
            f"    protocol: {protocol}\n    base_url: {url}\n    api_key_file: key.txt\n"
        )
        code = run_cli([
            "-p", "--config", str(config), "--cwd", str(workspace), _USER, "--json",
        ])
    output = capsys.readouterr()
    payload = json.loads(output.out)
    assert code == 1 and payload["ok"] is False
    assert len(requests) == 3
    error = payload["error"]
    assert error["code"] == "model_response_truncated"
    assert "output limit" in error["message"] and "reasoning" in error["next_steps"][0]
    details = error["details"]
    assert details["stop_reason"] == reason and details["output_tokens"] == 32000
    if wire_api == "responses":
        assert details["status"] == "incomplete"
    assert details["usage"]["requests"] == 3
    assert details["usage"]["output_tokens"] == 96768
    store = SessionStore(snow_config)
    row, = store.list_sessions()["sessions"]
    assert row.turn_count == row.message_count == 0
    unfinished = store.load_session(row.session_id).unfinished
    assert unfinished.state == "failed" and unfinished.error_code == payload["error"]["code"]
    assert unfinished.request.user_text == _USER
    assert "agent_transport_retry" not in output.err
    records = [
        json.loads(line.split("agent_model_response ", 1)[1])
        for line in output.err.splitlines() if "agent_model_response " in line
    ]
    assert [r["output_tokens"] for r in records] == [32768, 32000, 32000]
    assert all(r["stop_reason"] == reason and r["wire_api"] == wire_api for r in records)
    assert all(marker not in str(output) for marker in (_KEY, _BODY, _USER, url))


@pytest.mark.parametrize("exhausted", [True, False])
def test_agent_run_handles_proxied_429_with_a_bounded_retry_budget(
    tmp_path, capsys, info_logs, monkeypatch, exhausted,
):
    requests = []
    waits = []
    message = (
        "已达到 Token Plan 用量上限：请升级 Token Plan 套餐或购买积分补充用量。 (2056)"
        if exhausted else _BODY
    )

    async def record_wait(retry_at, cancel):
        waits.append(retry_at)

    monkeypatch.setattr("snow_agent.core.agent_recovery._wait_until", record_wait)

    class Handler(_QuietHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            requests.append(self.path)
            error = {"type": "rate_limit_error", "message": message}
            body = json.dumps({"type": "error", "error": error}).encode()
            self.reply(429, "application/json", body)

    config = tmp_path / "models.yaml"
    (tmp_path / "key.txt").write_text(_KEY)
    with _loopback(Handler) as url:
        config.write_text(
            "models:\n  - id: test-model\n    model: test-model\n    provider: proxy\n"
            f"    protocol: anthropic\n    base_url: {url}\n    api_key_file: key.txt\n"
        )
        code = run_cli([
            "-p", "--config", str(config), "--cwd", str(tmp_path), _USER, "--json",
        ])
    output = capsys.readouterr()
    payload = json.loads(output.out)
    assert code == 1 and payload["ok"] is False
    error = payload["error"]
    assert "agent_transport_retry" not in output.err
    assert all(marker not in str(payload) + output.err for marker in ("(2056)", "购买积分", _KEY, _BODY))
    if not exhausted:
        assert len(requests) == 5 and len(waits) == 4
        assert "Possible temporary rate limit" in output.err and "Repeated rate limit" in output.err
        assert error["code"] == "model_rate_limited"
        assert error["details"]["recovery"] == {
            "kind": "unknown", "state": "paused", "retry_at": None, "windows": [],
            "suspected_window": True,
        }
        return
    assert len(requests) == 1 and not waits and "retry at" not in output.err
    assert error["code"] == "model_quota_exhausted"
    assert error["next_steps"][0] == "Add credits or adjust the provider's spending limit."
    assert error["details"]["recovery"] == {
        "kind": "budget", "state": "paused", "retry_at": None, "windows": [],
    }


@pytest.mark.parametrize("last", ["tool_then_truncated", 529])
def test_agent_run_json_stream_interruption(
    tmp_path, snow_config, capsys, info_logs, monkeypatch, last
):
    monkeypatch.setattr(
        "snow_agent.core.agent_transport_retry.RETRY_DELAYS_S", (0, 0, 0)
    )
    monkeypatch.setattr("snow_agent.core.agent_transport_retry.HTTP_529_DELAYS_S", (0, 0, 0))
    # Add the query marker on the SDK request while keeping the normal endpoint path.
    def client(base_url: str, api_key: str) -> AsyncOpenAI:
        return AsyncOpenAI(
            base_url=base_url, api_key=api_key, default_query={"token": _QUERY}, max_retries=0
        )

    monkeypatch.setattr(model_openai, "_openai_sdk_client", client)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = tmp_path / "models.yaml"
    (tmp_path / "key.txt").write_text(_KEY)
    with _model_endpoint("tool_then_truncated", last) as (url, requests):
        config.write_text(
            f"models:\n"
            f"  - id: local-model\n    model: local-model\n    provider: loopback\n"
            f"    protocol: openai\n    base_url: {url}\n    api_key_file: key.txt\n"
        )
        code = run_cli(
            [
                "-p",
                "--config",
                str(config),
                "--cwd",
                str(workspace),
                _USER,
                "--json",
            ]
        )
    assert code == 1
    output = capsys.readouterr()
    payload = json.loads(output.out)
    if last == 529:
        assert payload["error"]["code"] == "model_request_failed"
        assert "HTTP 529" in payload["error"]["message"]
        assert "3 retries" in payload["error"]["message"]
        assert any("Retry later" in step for step in payload["error"]["next_steps"])
    else:
        assert payload["error"]["code"] == "model_stream_interrupted"
        assert "while reading" in payload["error"]["message"]
        assert any("proxy" in step for step in payload["error"]["next_steps"])
    assert len(requests) == len(RETRY_DELAYS_S) + 1
    assert urlsplit(requests[0][0]).query == f"token={_QUERY}"
    assert not (workspace / "unexpected.txt").exists()
    store = SessionStore(snow_config)
    row, = store.list_sessions()["sessions"]
    assert row.turn_count == row.message_count == 0
    unfinished = store.load_session(row.session_id).unfinished
    assert unfinished.state == "failed" and unfinished.error_code == payload["error"]["code"]
    assert unfinished.request.user_text == _USER
    assert _model_errors(output.err)[0]["code"] == "model_stream_interrupted"
    assert all(marker not in str(output) for marker in (_KEY, _QUERY, _BODY, _USER))


@contextmanager
def _tool_and_stream_endpoint(script: list[str], *, bash_command: str):
    """Loopback OpenAI Chat Completions server for tool execution + stream faults."""
    requests: list[dict] = []

    class Handler(_QuietHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(body)
            mode = script[min(len(requests), len(script)) - 1]
            if mode == "before_headers":
                self.close_connection = True
                return
            if mode == "bash_tool":
                frames = (
                    _sse(
                        _chat_chunk(
                            {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_bash_1",
                                        "type": "function",
                                        "function": {
                                            "name": "Bash",
                                            "arguments": json.dumps({"command": bash_command}),
                                        },
                                    }
                                ]
                            }
                        ),
                        _chat_chunk({}, "tool_calls"),
                    )
                    + b"data: [DONE]\n\n"
                )
                self.reply(200, "text/event-stream", frames)
                return
            if mode == "half_tool_truncated":
                # Only half of a Write call arrives before the connection cuts off.
                frames = _sse(
                    _chat_chunk(
                        {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_half_tool",
                                    "type": "function",
                                    "function": {
                                        "name": "Write",
                                        "arguments": '{"path":"unexpected.txt","cont',
                                    },
                                }
                            ]
                        }
                    )
                )
                self.reply(200, "text/event-stream", frames, missing=32)
                return
            if mode == "final":
                frames = (
                    _sse(
                        _chat_chunk({"content": "completed cleanly"}),
                        _chat_chunk({}, "stop"),
                    )
                    + b"data: [DONE]\n\n"
                )
                self.reply(200, "text/event-stream", frames)
                return
            raise AssertionError(f"unexpected scripted mode: {mode!r}")

    with _loopback(Handler) as url:
        yield f"{url}/v1", requests


def _write_loopback_models(tmp_path: Path, url: str) -> tuple[Path, Path]:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    (tmp_path / "key.txt").write_text(_KEY, encoding="utf-8")
    config = tmp_path / "models.yaml"
    config.write_text(
        "models:\n"
        "  - id: local-model\n"
        "    model: local-model\n"
        "    provider: loopback\n"
        "    protocol: openai\n"
        f"    base_url: {url}\n"
        "    api_key_file: key.txt\n",
        encoding="utf-8",
    )
    return workspace, config


def test_agent_run_auto_recovers_after_transient_stream_cut_and_keeps_tool_once(
    tmp_path, snow_config, capsys, info_logs, monkeypatch
):
    snow_config.mkdir(parents=True, exist_ok=True)
    (snow_config / "config.yaml").write_text(
        "agent:\n  transport_retry_timeout: 10s\n", encoding="utf-8"
    )
    monkeypatch.setattr("snow_agent.core.agent_transport_retry.RETRY_DELAYS_S", (0.01, 0.01, 0.01))
    cmd = shell_command(
        "printf x >> count.txt && printf ran",
        "Add-Content -NoNewline -Encoding ascii count.txt x; Write-Output ran",
    )
    script = [
        "bash_tool",
        "before_headers",
        "half_tool_truncated",
        "before_headers",
        "half_tool_truncated",
        "final",
    ]
    with _tool_and_stream_endpoint(script, bash_command=cmd) as (url, requests):
        workspace, config = _write_loopback_models(tmp_path, url)
        code = run_cli(
            ["-p", "--config", str(config), "--cwd", str(workspace), "run step", "--json"]
        )
    assert code == 0
    output = capsys.readouterr()
    payload = json.loads(output.out)
    assert payload["ok"] is True
    assert payload["reply"] == "completed cleanly"
    assert payload["files"] == [{"path": "count.txt", "change": "created"}]
    assert (workspace / "count.txt").read_text(encoding="utf-8") == "x"
    assert not (workspace / "unexpected.txt").exists()
    assert len(requests) == 6
    retries = [
        json.loads(line.split("agent_transport_retry ", 1)[1])
        for line in output.err.splitlines()
        if "agent_transport_retry " in line
    ]
    assert [r["attempt"] for r in retries] == [1, 2, 3, 4]
    assert all(r["timeout_s"] == 10.0 and r["remaining_s"] > 0 for r in retries)
    saved = SessionStore(snow_config).load_session(payload["session_id"])
    assert saved.turn_count == 1 and saved.unfinished is None


def test_agent_run_exhausted_stream_cut_saves_progress_and_resumes_same_session(
    tmp_path, snow_config, capsys, info_logs, monkeypatch
):
    monkeypatch.setattr("snow_agent.core.agent_transport_retry.RETRY_DELAYS_S", (0.01, 0.01, 0.01))
    cmd = shell_command(
        "printf x >> count.txt && printf ran",
        "Add-Content -NoNewline -Encoding ascii count.txt x; Write-Output ran",
    )
    # Request 1 completes Bash; request 2 cuts mid-tool-call for initial + 3 retries;
    # resumed session gets the final answer on request 6.
    script = [
        "bash_tool",
        "half_tool_truncated",
        "half_tool_truncated",
        "half_tool_truncated",
        "half_tool_truncated",
        "final",
    ]
    with _tool_and_stream_endpoint(script, bash_command=cmd) as (url, requests):
        workspace, config = _write_loopback_models(tmp_path, url)
        code = run_cli(
            ["-p", "--config", str(config), "--cwd", str(workspace), "run step", "--json"]
        )
        assert code == 1
        failed = json.loads(capsys.readouterr().out)
        assert failed["ok"] is False
        assert failed["error"]["code"] == "model_stream_interrupted"
        sid = failed["error"]["details"]["session_id"]
        assert sid.startswith("s-")
        assert failed["error"]["details"]["files"] == [{"path": "count.txt", "change": "created"}]
        assert any(f"snow -p --session {sid}" in step for step in failed["error"]["next_steps"])
        assert len(requests) == 5
        assert (workspace / "count.txt").read_text(encoding="utf-8") == "x"
        assert not (workspace / "unexpected.txt").exists()

        # The failed turn stays unfinished (not committed) with the paired tool result saved.
        assert run_cli(["agent", "sessions", "show", sid, "--messages", "--json"]) == 0
        before = json.loads(capsys.readouterr().out)
        assert before["session"]["turn_count"] == 0
        assert before["session"]["message_count"] == 0
        assert before["messages"] == [] and before["turns"] == []
        assert before["unfinished"]["state"] == "failed"
        assert before["unfinished"]["error_code"] == "model_stream_interrupted"
        assert before["unfinished"]["tool_call_count"] == 1
        assert before["unfinished"]["files"] == [{"path": "count.txt", "change": "created"}]

        # Reopen the same session via the CLI without re-running the completed tool.
        monkeypatch.setattr("sys.stdin", io.StringIO(""))
        code = run_cli(["-p", "--config", str(config), "--session", sid, "--json"])
        assert code == 0
        resumed = json.loads(capsys.readouterr().out)

    assert resumed["ok"] is True
    assert resumed["session_id"] == sid
    assert resumed["reply"] == "completed cleanly"
    assert resumed["files"] == [{"path": "count.txt", "change": "created"}]
    assert (workspace / "count.txt").read_text(encoding="utf-8") == "x"
    assert not (workspace / "unexpected.txt").exists()
    assert len(requests) == 6
    resumed_messages = requests[-1]["messages"]
    tool_results = [m for m in resumed_messages if m.get("role") == "tool"]
    assert [m["tool_call_id"] for m in tool_results] == ["call_bash_1"]
    assert "call_half_tool" not in json.dumps(resumed_messages)

    assert run_cli(["agent", "sessions", "show", sid, "--messages", "--json"]) == 0
    after = json.loads(capsys.readouterr().out)
    assert after["session"]["turn_count"] == 1
    assert "unfinished" not in after
    assert [m["role"] for m in after["messages"]] == ["user", "assistant", "tool", "assistant"]


def test_transport_retry_timeout_and_cli_timeout_are_independent(
    tmp_path, snow_config, capsys, monkeypatch
):
    snow_config.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("snow_agent.core.agent_transport_retry.RETRY_DELAYS_S", (0.2, 0.2, 0.2))
    with _model_endpoint("before_headers") as (url, requests):
        workspace, config = _write_loopback_models(tmp_path, url)

        # Long retry timeout in config.yaml, short --timeout on CLI -> CLI run budget wins.
        (snow_config / "config.yaml").write_text(
            "agent:\n  transport_retry_timeout: 30s\n", encoding="utf-8"
        )
        started = time.monotonic()
        code = run_cli(
            [
                "-p",
                "--config",
                str(config),
                "--cwd",
                str(workspace),
                "--timeout",
                "0.12s",
                "run",
                "--json",
            ]
        )
        elapsed = time.monotonic() - started
        assert code == 1
        assert elapsed < 2.0
        payload = json.loads(capsys.readouterr().out)
        assert payload["error"]["code"] == "agent_run_timeout"

        # Short retry timeout in config.yaml, long --timeout on CLI -> retry timeout stops first.
        requests.clear()
        (snow_config / "config.yaml").write_text(
            "agent:\n  transport_retry_timeout: 0.05s\n", encoding="utf-8"
        )
        started = time.monotonic()
        code = run_cli(
            [
                "-p",
                "--config",
                str(config),
                "--cwd",
                str(workspace),
                "--timeout",
                "30s",
                "run",
                "--json",
            ]
        )
        elapsed = time.monotonic() - started
        assert code == 1
        assert elapsed < 2.0
        payload = json.loads(capsys.readouterr().out)
        assert payload["error"]["code"] == "model_request_failed"
        assert payload["error"]["details"].get("transient") is True
        assert len(requests) == 2


def _git(cwd: Path, *args: str, **kwargs) -> bytes:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, timeout=10, **kwargs
    ).stdout


def _pkt_line_cut(body: bytes) -> int:
    offset = 0
    while offset < len(body):
        size = int(body[offset : offset + 4], 16)
        if size > _PKT_GAP + 4:
            return offset + size - _PKT_GAP
        offset += max(4, size)
    raise AssertionError("git-upload-pack sent no packet large enough for the test")


@contextmanager
def _git_endpoint(root: Path):
    release_upload = threading.Event()

    class Handler(_QuietHandler):
        def do_GET(self) -> None:
            self.serve_git()

        def do_POST(self) -> None:
            self.serve_git()

        def serve_git(self) -> None:
            url = urlsplit(self.path)
            mode, path = url.path[1:].split("/", 1)
            length = int(self.headers.get("Content-Length", "0"))
            request_body = self.rfile.read(length)
            response = _git(
                root,
                "http-backend",
                input=request_body,
                env={
                    **os.environ,
                    "GIT_PROJECT_ROOT": str(root),
                    "GIT_HTTP_EXPORT_ALL": "1",
                    "PATH_INFO": f"/{path}",
                    "QUERY_STRING": url.query,
                    "REQUEST_METHOD": self.command,
                    "CONTENT_LENGTH": str(length),
                    "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                    "HTTP_GIT_PROTOCOL": self.headers.get("Git-Protocol", ""),
                },
            )
            headers, body = response.split(b"\r\n\r\n", 1)
            headers = dict(line.decode().split(": ", 1) for line in headers.splitlines())
            status = int(headers.get("Status", "200").split()[0])
            content_type = headers["Content-Type"]
            if mode == "cut" and status == 200 and request_body[4:].startswith(b"command=fetch"):
                cut = _pkt_line_cut(body)
                assert release_upload.wait(10), "Bash never handed the clone off to the background"
                self.reply(status, content_type, body[:cut], missing=len(body) - cut)
            else:
                self.reply(status, content_type, body)

    with _loopback(Handler) as url:
        try:
            yield url, release_upload
        finally:
            release_upload.set()


def test_real_git_background_and_sdk_failure_are_independent(tmp_path, monkeypatch):
    monkeypatch.setenv("LC_ALL", "C")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    upstream = tmp_path / "upstream.git"
    _git(tmp_path, "init", str(upstream))
    data = random.Random(0).randbytes(128 * 1024)
    (upstream / "data.bin").write_bytes(data)
    _git(upstream, "add", "data.bin")
    _git(
        upstream,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-m",
        "Seed upload-pack fixture",
    )

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    tools = WorkspaceTools(workspace)
    try:
        with _git_endpoint(tmp_path) as (url, release_upload):
            _git(
                workspace,
                "-c",
                "protocol.version=2",
                "clone",
                f"{url}/full/upstream.git",
                "complete",
            )
            assert (workspace / "complete" / "data.bin").read_bytes() == data
            assert _git(workspace / "complete", "status", "--porcelain") == b""
            command = shlex.join(
                [
                    "git",
                    "-c",
                    "protocol.version=2",
                    "clone",
                    f"{url}/cut/upstream.git",
                    "incomplete",
                ]
            )
            result = tools.execute("Bash", {"command": command, "timeout": 1})
            assert result["data"].get("backgrounded") is True, result
            release_upload.set()

            async def await_clone_notification():
                assert await tools.background.wait_for_change(timeout=8)
                return tools.background.pop_next_delivery()

            notification = asyncio.run(await_clone_notification())

        assert isinstance(notification, BackgroundNotification)
        assert notification.command_id == result["data"]["command_id"] == "bg-1"
        assert notification.exit_code == 128
        assert _GIT_ERROR in notification.stderr

        monkeypatch.setattr(
            "snow_agent.core.agent_transport_retry.RETRY_DELAYS_S", (0, 0, 0)
        )
        attempts = len(RETRY_DELAYS_S) + 1
        with _model_endpoint(
            *(("tool_then_truncated",) * attempts), "complete"
        ) as (url, requests):
            before = (neutral_user_message("earlier turn"),)
            session = AgentSession(_entry(url), tools, initial_history=before)
            transcript = []
            writer = TranscriptWriter(transcript.append, width=200, palette=None)

            async def fail_then_deliver_again():
                await writer.show_event(
                    BackgroundNotificationDelivered(notifications=(notification,))
                )
                events = []
                prompt = format_background_notification(notification)
                async for event in session.run_turn(
                    prompt, _KEY, initial_notifications=(notification,)
                ):
                    events.append(event)
                    await writer.show_event(event)
                writer.finish_turn()

                terminal = [
                    e for e in events if isinstance(e, (TurnFailed, TurnFinished, TurnCancelled))
                ]
                assert len(terminal) == 1 and isinstance(terminal[0], TurnFailed)
                failure = terminal[0]
                assert failure.code == "model_stream_interrupted"
                assert failure.rolled_back_notifications == (notification,)
                assert any(isinstance(event, TurnTextDelta) for event in events)
                assert len(requests) == attempts
                assert not any(isinstance(event, ToolCallStarted) for event in events)
                assert session.conversation_history == before
                assert not (workspace / "unexpected.txt").exists()

                assert tools.background.pop_next_delivery() == notification
                recovered = [
                    event
                    async for event in session.run_turn(
                        prompt,
                        _KEY,
                        initial_notifications=(notification,),
                    )
                ]
                assert isinstance(recovered[-1], TurnFinished)
                assert not tools.background.has_pending_deliveries

            asyncio.run(fail_then_deliver_again())
            assert len(requests) == attempts + 1
            for _, request in requests:
                assert (
                    sum(_GIT_ERROR in (msg.get("content") or "") for msg in request["messages"])
                    == 1
                )

        rendered = "".join(transcript)
        bash_row = rendered.index("exit 128")
        git_summary = rendered.index(_GIT_ERROR, bash_row)
        model_error = rendered.index("error[model_stream_interrupted]", git_summary)
        assert "while reading" in rendered[model_error:]
    finally:
        tools.close()


def test_one_truncation_recovers_without_an_error(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "snow_agent.core.agent_transport_retry.RETRY_DELAYS_S", (0, 0, 0)
    )
    tools = WorkspaceTools(tmp_path)
    try:
        with _model_endpoint("tool_then_truncated", "complete") as (url, requests):
            session = AgentSession(_entry(url), tools)
            transcript: list[str] = []
            writer = TranscriptWriter(transcript.append, width=200, palette=None)

            async def run() -> list:
                events = []
                async for event in session.run_turn("task", _KEY):
                    events.append(event)
                    await writer.show_event(event)
                writer.finish_turn()
                return events

            events = asyncio.run(run())
        assert isinstance(events[-1], TurnFinished)
        assert events[-1].reply == "partial"
        assert any(isinstance(event, TransportRetry) for event in events)
        assert not any(isinstance(event, ToolCallStarted) for event in events)
        assert len(requests) == 2
        assert not (tmp_path / "unexpected.txt").exists()
        rendered = "".join(transcript)
        assert "error[model_stream_interrupted]" not in rendered
        assert "partial" in rendered
    finally:
        tools.close()


def test_transport_retry_drops_unprinted_partial_output() -> None:
    transcript: list[str] = []
    writer = TranscriptWriter(transcript.append, width=80, palette=None)

    async def run() -> None:
        await writer.show_event(ThinkingDelta("torn thought"))
        await writer.show_event(TransportRetry())
        await writer.show_event(TurnTextDelta("par"))
        await writer.show_event(TransportRetry())
        await writer.show_event(TurnTextDelta("done"))
        await writer.show_event(TurnFinished("done", ()))
        writer.finish_turn()

    asyncio.run(run())
    rendered = "".join(transcript)
    assert "torn thought" not in rendered
    assert "par" not in rendered
    assert "done" in rendered
    assert "error[model_stream_interrupted]" not in rendered


# ---- OpenCode gateway session header -----------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://opencode.ai/inference/go/openai/v1", True),
        ("https://opencode.ai/inference/openai/v1", True),
        ("https://opencode.ai/zen/go/v1", True),
        ("https://opencode.ai/zen/v1", True),
        ("https://api.openai.com/v1", False),
        ("https://opencode.ai/docs", False),
        ("http://127.0.0.1:9/v1", False),
    ],
)
def test_opencode_gateway_detection(url: str, expected: bool) -> None:
    assert _is_opencode_gateway(url) is expected


def _gateway_entry(url: str, headers: dict[str, str] | None = None) -> ModelEntry:
    return ModelEntry(
        id="local-model",
        model="local-model",
        provider="opencode-go",
        protocol="openai",
        base_url=url,
        api_key_path=Path("/unused-key-file"),
        headers=headers,
    )


@pytest.mark.parametrize(
    ("base_url", "session_id", "headers", "expected"),
    [
        (
            "https://opencode.ai/inference/go/openai/v1",
            "s-fixed001",
            None,
            {"x-opencode-session": "s-fixed001"},
        ),
        ("https://opencode.ai/zen/go/v1", "s-fixed001", None, {"x-opencode-session": "s-fixed001"}),
        ("https://api.openai.com/v1", "s-fixed001", None, None),
        ("https://opencode.ai/inference/go/openai/v1", None, None, None),
        (
            "https://opencode.ai/inference/go/openai/v1",
            "s-fixed001",
            {"x-opencode-session": "ses-explicit"},
            {"x-opencode-session": "ses-explicit"},
        ),
        (
            "https://opencode.ai/inference/go/openai/v1",
            "s-fixed001",
            {"x-api-key": "{api_key}"},
            {"x-api-key": _KEY, "x-opencode-session": "s-fixed001"},
        ),
    ],
)
def test_resolve_headers_opencode_session(
    base_url: str,
    session_id: str | None,
    headers: dict[str, str] | None,
    expected: dict[str, str] | None,
) -> None:
    assert _resolve_headers(_gateway_entry(base_url, headers), _KEY, session_id) == expected


def _capture_create_stream(monkeypatch, captured: dict) -> None:
    class _EmptyStream:
        def __aiter__(self) -> object:
            return self

        async def __anext__(self) -> object:
            raise StopAsyncIteration

    async def fake_create_stream(client: object, request_kwargs: dict, provider: str) -> object:
        del client, provider
        captured.update(request_kwargs)
        return _EmptyStream()

    monkeypatch.setattr(model_openai, "_create_stream", fake_create_stream)


def _consume_once(adapter: object) -> None:
    async def consume() -> None:
        async for _event in adapter.stream([neutral_user_message(_USER)], [], _KEY):
            pass

    asyncio.run(consume())


def test_chat_completions_adapter_sends_opencode_session(monkeypatch) -> None:
    captured: dict = {}
    _capture_create_stream(monkeypatch, captured)
    adapter = build_adapter(
        _gateway_entry("https://opencode.ai/inference/go/openai/v1"), "s-fixed001"
    )
    with pytest.raises(SnowError):
        _consume_once(adapter)
    assert captured["extra_headers"]["x-opencode-session"] == "s-fixed001"


def test_chat_completions_adapter_omits_session_header_off_gateway(monkeypatch) -> None:
    captured: dict = {}
    _capture_create_stream(monkeypatch, captured)
    adapter = build_adapter(_gateway_entry("http://127.0.0.1:9/v1"), "s-fixed001")
    with pytest.raises(SnowError):
        _consume_once(adapter)
    assert not captured.get("extra_headers")
