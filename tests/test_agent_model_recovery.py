"""Provider quota classification and resumable model requests."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from snow_agent.core.agent_recovery import schedule_retry
from snow_agent.core.agent_session_store import SessionStore
from snow_agent.core.model_limits import LimitSignal, classify_limit
from test_agent_first_run_e2e import LocalEndpoints, PtyCli, _chat_env, _press, _sse_delta

NOW = datetime(2026, 12, 9, tzinfo=timezone.utc).timestamp()
ALI = "https://coding-intl.dashscope.aliyuncs.com/v1"
OPENAI = "https://api.openai.com/v1"


def test_minute_limits_use_retry_after_then_the_triggered_reset():
    rpm = {"error": {"code": "rate_limit_exceeded", "message": "Requests per min (RPM)"}}
    headers = {
        "X-RateLimit-Reset-Requests": "1m2.25s",
        "x-ratelimit-reset-tokens": "5m",
        "x-ratelimit-remaining-tokens": "8000",
        "Retry-After": "Wed, 09 Dec 2026 00:00:05 GMT",
    }
    assert classify_limit(base_url=OPENAI, status=429, body=rpm, headers=headers, now=NOW) == (
        LimitSignal("minute", NOW + 5)
    )
    del headers["Retry-After"]
    assert classify_limit(base_url=OPENAI, status=429, body=rpm, headers=headers, now=NOW) == (
        LimitSignal("minute", NOW + 62.25)
    )
    anthropic = {"type": "error", "error": {"type": "rate_limit_error"}}
    headers = {
        "anthropic-ratelimit-input-tokens-remaining": "0",
        "anthropic-ratelimit-input-tokens-reset": "2026-12-09T00:00:04Z",
        "anthropic-ratelimit-output-tokens-reset": "2026-12-09T00:01:04Z",
    }
    assert classify_limit(
        base_url="https://api.anthropic.com", status=429, body=anthropic,
        headers=headers, now=NOW,
    ) == LimitSignal("minute", NOW + 4)


def test_coding_plan_latest_triggered_window_and_documented_fallbacks():
    def classify(message, headers=None, **details):
        return classify_limit(
            base_url=ALI, status=429, now=NOW, headers=headers or {},
            body={"error": {"message": message, **details}},
        )

    assert classify("hour allocated quota exceeded") == (
        LimitSignal("window", NOW + 5 * 3600, ("hour",), estimated=True)
    )
    assert classify("week allocated quota exceeded; hour allocated quota exceeded") == (
        LimitSignal("window", datetime(2026, 12, 13, 16, tzinfo=timezone.utc).timestamp(),
                    ("hour", "week"), estimated=True)
    )
    assert classify("month allocated quota exceeded; hour allocated quota exceeded") == (
        LimitSignal("window", None, ("hour", "month"), estimated=True)
    )
    assert classify(
        "hour allocated quota exceeded", {"Retry-After": "60"},
        errors=[{"window": "month", "reset_at": "2026-12-10T00:00:00Z"}],
    ) == LimitSignal("window", NOW + 86400, ("hour", "month"))


def test_conservative_window_probes_once_and_new_deadlines_can_extend_it():
    hour = LimitSignal("window", NOW + 5 * 3600, ("hour",), estimated=True)
    first = schedule_retry(hour, None, now=NOW)
    assert first.waiting and first.retry_at == hour.retry_at
    elapsed = NOW + 5 * 3600
    repeated_estimate = replace(hour, retry_at=elapsed + 5 * 3600)
    assert not schedule_retry(repeated_estimate, first, now=elapsed).waiting
    explicit_reset = replace(hour, retry_at=elapsed + 3600, estimated=False)
    assert schedule_retry(explicit_reset, first, now=elapsed).waiting
    month = LimitSignal("window", windows=("month",))
    assert not schedule_retry(month, first, now=elapsed).waiting


def test_budget_and_unknown_429_are_distinct():
    def classify(body, status=429):
        return classify_limit(
            base_url=OPENAI, status=status, body=body, now=NOW,
            headers={"retry-after": "2"},
        )

    assert classify({"code": "insufficient_quota"}) == LimitSignal("budget")
    assert classify({"message": "Your credit balance is too low"}, 400) == LimitSignal("budget")
    assert classify({"other": "potentially private data"}) == LimitSignal("unknown", NOW + 2)
    assert classify({"type": "rate_limit_error", "details": {
        "error_code": "enforced_spend_limit_reached",
    }}) == LimitSignal(
        "window", datetime(2027, 1, 1, tzinfo=timezone.utc).timestamp(), ("month",)
    )


@pytest.mark.parametrize("kind", ["minute", "unknown"])
def test_short_retry_budget_and_minute_fallback(kind):
    signal = LimitSignal(kind)
    first = schedule_retry(signal, None, now=NOW)
    assert first.waiting and first.retry_at == NOW + 60
    second = schedule_retry(signal, first, now=NOW + 60)
    assert second.waiting and second.retry_at == NOW + 120
    stopped = schedule_retry(signal, second, now=NOW + 120)
    assert not stopped.waiting and stopped.kind == kind

    long_signal = LimitSignal(kind, NOW + 180)
    deferred = schedule_retry(long_signal, None, now=NOW)
    assert deferred.waiting and deferred.retry_at == NOW + 180
    assert not schedule_retry(
        replace(long_signal, retry_at=NOW + 360), deferred, now=NOW + 180
    ).waiting


class QuotaEndpoint(LocalEndpoints):
    def __init__(self, *, after: str, error: dict | None = None, tools: bool = True):
        self.after = after
        self.error = error or {"code": "rate_limit_exceeded", "message": "Tokens per min (TPM)"}
        self.tools = tools
        super().__init__()

    def chat_error(self):
        if len(self.chat_requests) == (2 if self.tools else 1):
            return 429, {"Retry-After": self.after}, {"error": self.error}
        return None

    def chat_stream_chunks(self, body):
        if self.tools and len(self.chat_requests) == 1:
            return [
                _sse_delta({"tool_calls": [{
                    "index": 0, "id": "one-tool", "type": "function",
                    "function": {"name": "Bash", "arguments": '{"command":"echo once >> runs"}'},
                }]}),
                _sse_delta({}, finish_reason="tool_calls"),
                "data: [DONE]\n\n",
            ]
        return super().chat_stream_chunks(body)


@pytest.mark.e2e
@pytest.mark.skipif(os.name != "posix", reason="the PTY harness is POSIX-only")
def test_chat_reopens_at_the_same_deadline_and_reuses_the_completed_tool(tmp_path: Path):
    endpoint = QuotaEndpoint(after="6")
    store = SessionStore(tmp_path / "config")
    env = _chat_env(store.base_dir, endpoint)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    chat = PtyCli(["agent", "chat"], env=env, cwd=workspace)
    try:
        chat.wait_for("/workspace")
        _press(chat, "continue this original turn", "\r", gap=0.15)
        chat.wait_for("retry at")
        rows = store.list_sessions()["sessions"]
        assert len(rows) == 1 and rows[0].turn_count == 0
        sid = rows[0].session_id
        pending = store.load_session(sid).pending
        assert pending is not None and pending.recovery.retry_at is not None
        _press(chat, "/exit", "\r", gap=0.15)
        assert chat.wait_exit() == 0
        assert len(endpoint.chat_requests) == 2
        chat.close()

        chat = PtyCli(["agent", "chat", "--session", sid], env=env, cwd=workspace)
        chat.wait_for("retry at")
        assert len(endpoint.chat_requests) == 2
        assert store.load_session(sid).pending == pending
        chat.wait_for("(done)", timeout=15)
        assert time.time() >= pending.recovery.retry_at
        assert len(endpoint.chat_requests) == 3
        assert endpoint.chat_requests[1] == endpoint.chat_requests[2]
        assert (workspace / "runs").read_text() == "once\n"
        _press(chat, "/exit", "\r", gap=0.15)
        assert chat.wait_exit() == 0
        saved = store.load_session(sid)
        assert saved.pending is None and saved.turn_count == 1
    finally:
        chat.close()
        endpoint.stop()


@pytest.mark.e2e
@pytest.mark.skipif(os.name != "posix", reason="the PTY harness is POSIX-only")
def test_wait_can_be_cancelled_without_another_request(tmp_path: Path):
    endpoint = QuotaEndpoint(after="3600", tools=False)
    store = SessionStore(tmp_path / "config")
    env = _chat_env(store.base_dir, endpoint)
    chat = PtyCli(["agent", "chat"], env=env, cwd=tmp_path)
    try:
        chat.wait_for("e2e-chat-model")
        _press(chat, "cancel me", "\r", gap=0.15)
        chat.wait_for("retry at")
        _press(chat, "\x03", gap=0.15)
        chat.wait_for("turn cancelled.")
        assert len(endpoint.chat_requests) == 1
        assert store.list_sessions()["sessions"] == []
        _press(chat, "/exit", "\r", gap=0.15)
        assert chat.wait_exit() == 0
    finally:
        chat.close()
        endpoint.stop()


@pytest.mark.e2e
def test_cli_budget_block_requires_manual_resume_without_rerunning_the_tool(tmp_path):
    endpoint = QuotaEndpoint(after="0", error={"code": "insufficient_quota"})
    store = SessionStore(tmp_path / "config")
    env = {**os.environ, **_chat_env(store.base_dir, endpoint)}

    def run(*args: str):
        result = subprocess.run(
            [sys.executable, "-m", "snow_agent", "agent", "run", *args, "--json"],
            env=env, cwd=tmp_path, capture_output=True, check=False, timeout=15,
        )
        return result.returncode, json.loads(result.stdout)

    try:
        code, payload = run("--task", "run the tool and answer")
        assert code == 1 and payload["error"]["code"] == "model_quota_exhausted"
        details = payload["error"]["details"]
        sid = details["session_id"]
        assert details["recovery"]["kind"] == "budget"
        assert len(endpoint.chat_requests) == 2
        code, payload = run("--session", sid, "--task", "this should wait")
        assert code == 1 and payload["error"]["code"] == "model_recovery_pending"
        assert len(endpoint.chat_requests) == 2
        code, payload = run("--session", sid)
        assert code == 0
        assert payload["files"] == []  # Bash writes are outside the file ledger.
        assert endpoint.chat_requests[1] == endpoint.chat_requests[2]
        assert (tmp_path / "runs").read_text() == "once\n"
        assert store.load_session(sid).pending is None
    finally:
        endpoint.stop()


def test_existing_session_database_gets_an_additive_migration(tmp_path: Path):
    store = SessionStore(tmp_path)
    store.init()
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("DROP TABLE session_pending_requests")
        conn.execute("UPDATE meta SET value='1' WHERE key='schema_version'")
    assert store.list_sessions()["sessions"] == []
    backups = list(tmp_path.glob("*.v1-backup-*"))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as conn:
        version = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        assert version == ("1",)
