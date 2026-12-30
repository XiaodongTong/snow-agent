"""Provider quota classification and resumable model requests."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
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
    stopped = schedule_retry(repeated_estimate, first, now=elapsed)
    assert not stopped.waiting and stopped.retry_at is None
    explicit_reset = replace(hour, retry_at=elapsed + 3600, estimated=False)
    renewed = schedule_retry(explicit_reset, first, now=elapsed)
    assert renewed.waiting
    rolling = replace(explicit_reset, retry_at=elapsed + 7200)
    paused = schedule_retry(rolling, renewed, now=elapsed + 3600)
    assert not paused.waiting and paused.retry_at == rolling.retry_at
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


def test_token_plan_exhaustion_survives_proxying_without_overriding_reset_hints():
    url = "https://api.minimax.cn/anthropic/v1"
    message = "已达到 Token Plan 用量上限：请升级 Token Plan 套餐或购买积分补充用量。 (2056)"

    def classify(base_url=url, status=429, kind="rate_limit_error", text=message, headers=None):
        return classify_limit(
            base_url=base_url, status=status, headers=headers or {}, now=NOW,
            body={"type": "error", "error": {"type": kind, "message": text}},
        )

    assert classify() == LimitSignal("budget")
    assert classify(text="已达到Token Plan用量上限") == LimitSignal("budget")
    assert classify(base_url=OPENAI) == LimitSignal("budget")
    assert classify(base_url="https://proxy.example/v1", kind="rate_limit_exceeded") == LimitSignal("budget")
    assert classify(status=403) == LimitSignal("unknown")
    assert classify(kind="other", text="已达到 Token Plan 用量上限") == LimitSignal("unknown")
    assert classify(text="请求过于频繁 (2056)") == LimitSignal("unknown")
    assert classify(headers={"Retry-After": "2"}) == LimitSignal("unknown", NOW + 2)
    assert classify(headers={"Retry-After-Ms": "500"}) == LimitSignal("unknown", NOW + 0.5)
    assert classify(headers={"X-RateLimit-Reset-Tokens": "1m"}) == LimitSignal("unknown")
    assert classify(headers={
        "anthropic-ratelimit-requests-remaining": "0",
        "anthropic-ratelimit-requests-reset": "2026-12-09T00:00:04Z",
    }) == LimitSignal("minute", NOW + 4)


def test_quota_timing_uses_explicit_window_evidence_only():
    def classify(message="", headers=None, **fields):
        return classify_limit(
            base_url="https://proxy.example/v1", status=429, headers=headers or {}, now=NOW,
            body={"error": {"message": message, **fields}},
        )

    assert classify("余额不足，请充值") == LimitSignal("budget")
    assert classify(code="credit_balance_exhausted") == LimitSignal("budget")
    assert classify("5 小时用量上限已达到") == LimitSignal(
        "window", NOW + 18000, ("5h",), estimated=True
    )
    assert classify("You have exceeded the 5-hour usage quota", resets_in_seconds=30,
                    headers={"Retry-After": "50"}) == LimitSignal("window", NOW + 50, ("5h",))
    assert classify(limit_window_minutes=300, resets_at=NOW + 900,
                    headers={"Retry-After": "30"}) == LimitSignal("window", NOW + 900, ("5h",))
    assert classify(headers={
        "x-codex-primary-window-minutes": "300", "x-codex-primary-used-percent": "100.0",
        "x-codex-primary-reset-at": str(NOW + 75), "x-codex-secondary-used-percent": "40",
        "x-codex-secondary-reset-at": str(NOW + 5000),
    }) == LimitSignal("window", NOW + 75, ("5h",))
    assert classify(headers={
        "Anthropic-RateLimit-Unified-5h-Status": "rejected",
        "Anthropic-RateLimit-Unified-5h-Reset": str(NOW + 1200),
    }) == LimitSignal("window", NOW + 1200, ("5h",))
    assert classify("15-hour usage quota", reset_at=NOW + 18000) == LimitSignal("unknown", NOW + 18000)
    assert classify("Requests per min exceeded. 5-hour quota available.") == LimitSignal("minute")
    assert classify(headers={"X-RateLimit-Reset": "2m"}) == LimitSignal("unknown", NOW + 120)
    assert classify(headers={"Retry-After": "18000"}) == LimitSignal("unknown", NOW + 18000)
    assert classify(headers={"x-codex-primary-window-minutes": "300",
                             "x-codex-primary-used-percent": "50"}) == LimitSignal("unknown")
    assert classify(resets_at=NOW - 10, resets_in_seconds="invalid") == LimitSignal("unknown")


@pytest.mark.parametrize("kind", ["minute", "unknown"])
def test_short_retry_budget_and_minute_fallback(kind):
    signal = LimitSignal(kind)
    now, state = NOW, None
    for attempt, interval in enumerate((5, 10, 20, 30), 1):
        state = schedule_retry(signal, state, now=now)
        assert state.waiting and state.short_attempts == attempt
        assert now + interval <= state.retry_at <= now + interval * 1.1
        assert not state.suspected_window
        now = state.retry_at
    stopped = schedule_retry(signal, state, now=now)
    assert not stopped.waiting and stopped.kind == kind
    assert stopped.retry_at is None and stopped.windows == ()
    assert stopped.suspected_window == (kind == "unknown")
    assert stopped.public().get("suspected_window", False) == (kind == "unknown")
    assert stopped.error(pending=True).code == "model_rate_limited"

    long_signal = LimitSignal(kind, NOW + 180)
    deferred = schedule_retry(long_signal, None, now=NOW)
    assert deferred.waiting and deferred.retry_at == NOW + 180
    assert not schedule_retry(
        replace(long_signal, retry_at=NOW + 360), deferred, now=NOW + 180
    ).waiting
    assert not schedule_retry(signal, deferred, now=NOW + 180).waiting


def test_server_deadlines_share_the_short_budget_and_can_clarify_the_cause():
    first = schedule_retry(LimitSignal("unknown", NOW + 60), None, now=NOW)
    assert first.waiting and first.retry_at == NOW + 60
    second = schedule_retry(LimitSignal("minute", NOW + 120), first, now=NOW + 60)
    assert second.waiting and second.retry_at == NOW + 120 and second.short_seconds == 120
    assert not schedule_retry(LimitSignal("minute", NOW + 180), second, now=NOW + 120).waiting
    budget = schedule_retry(LimitSignal("budget"), second, now=NOW + 120)
    assert not budget.waiting and budget.error(pending=True).code == "model_quota_exhausted"
    window = schedule_retry(LimitSignal("window", NOW + 900, ("5h",)), second, now=NOW + 120)
    assert window.waiting and window.retry_at == NOW + 900 and window.windows == ("5h",)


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
        step, = [m.request_metrics for m in pending.messages if m.role == "assistant"]
        assert step.request_no == 1 and step.tool_call_count == 1
        _press(chat, "/exit", "\r", gap=0.15)
        chat.wait_for("Task still running")
        _press(chat, "y", gap=0.15)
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
        first, last = [m.request_metrics for m in saved.messages if m.role == "assistant"]
        assert first == step and last.request_no == 2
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
        row, = store.list_sessions()["sessions"]
        assert row.title == "cancel me" and row.turn_count == row.message_count == 0
        saved = store.load_session(row.session_id)
        assert saved.pending is None and saved.unfinished.state == "limit_cancelled"
        assert saved.unfinished.request.messages[0].display_text() == "cancel me"
        _press(chat, "/exit", "\r", gap=0.15)
        assert chat.wait_exit() == 0
    finally:
        chat.close()
        endpoint.stop()


class ModelQuotaEndpoint(LocalEndpoints):
    """``e2e-chat-model`` is out of quota for an hour; ``spare-model`` answers."""

    def chat_error(self):
        if self.chat_requests[-1]["model"] == "e2e-chat-model":
            error = {"code": "rate_limit_exceeded", "message": "Tokens per min (TPM)"}
            return 429, {"Retry-After": "3600"}, {"error": error}
        return None


def _two_model_env(config_dir: Path, endpoints: LocalEndpoints) -> dict[str, str]:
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
      - id: spare-model
""",
        encoding="utf-8",
    )
    (config_dir / "k.env").write_text("e2e-chat-key\n", encoding="utf-8")
    return {"SNOW_AGENT_CONFIG_DIR": str(config_dir)}


def _user_texts(body: dict) -> list[str]:
    return [
        message["content"] for message in body["messages"] if message.get("role") == "user"
    ]


@pytest.mark.e2e
@pytest.mark.skipif(os.name != "posix", reason="the PTY harness is POSIX-only")
def test_chat_shows_steer_confirmation_and_a_renewed_quota_wait(tmp_path: Path):
    release_retry = threading.Event()

    class RepeatedQuotaEndpoint(QuotaEndpoint):
        def chat_error(self):
            if len(self.chat_requests) == 2:
                release_retry.wait(timeout=15)
                return 429, {"Retry-After": self.after}, {"error": self.error}
            return super().chat_error()

    endpoint = RepeatedQuotaEndpoint(after="60", tools=False)
    store = SessionStore(tmp_path / "config")
    chat = PtyCli(["agent", "chat"], env=_chat_env(store.base_dir, endpoint), cwd=tmp_path)
    try:
        chat.wait_for("e2e-chat-model")
        _press(chat, "original task", "\r", gap=0.15)
        chat.wait_for("retry at")
        sid = store.list_sessions()["sessions"][0].session_id
        pending = store.load_session(sid).pending
        assert pending is not None and pending.recovery.deadline is not None

        before = len(chat.raw_output())
        _press(chat, "first steer", "\r", gap=0.15)
        chat.wait_for("queued · first steer", after=before, timeout=5)
        assert len(endpoint.chat_requests) == 1
        chat.send("\r")
        chat.wait_for("steering...：first steer", after=before, timeout=5)
        release_retry.set()
        chat.wait_for(
            f"limited again · retry at {pending.recovery.deadline}",
            after=before, timeout=5,
        )
        assert _user_texts(endpoint.chat_requests[1])[-2:] == ["original task", "first steer"]

        _press(chat, "second steer", "\r", gap=0.15)
        chat.wait_for("queued · second steer", timeout=5)
        chat.send("\r")
        chat.wait_for("echo: second steer (done)", timeout=5)
        assert _user_texts(endpoint.chat_requests[2])[-3:] == [
            "original task", "first steer", "second steer",
        ]
    finally:
        release_retry.set()
        chat.close()
        endpoint.stop()


@pytest.mark.e2e
@pytest.mark.skipif(os.name != "posix", reason="the PTY harness is POSIX-only")
def test_chat_input_is_never_held_by_a_quota_wait_or_a_paused_request(tmp_path: Path):
    """Enter ends the quota wait; a paused request follows the model switch."""
    endpoint = ModelQuotaEndpoint()
    store = SessionStore(tmp_path / "config")
    env = _two_model_env(store.base_dir, endpoint)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    chat = PtyCli(["agent", "chat"], env=env, cwd=workspace)
    try:
        chat.wait_for("/workspace")
        _press(chat, "original task", "\r", gap=0.15)
        chat.wait_for("retry at")
        # the second enter retries at once instead of waiting an hour;
        # the still-limited probe pauses the request with the steer kept
        _press(chat, "continue", "\r", gap=0.15)
        chat.wait_for("queued · continue")
        chat.send("\r")
        chat.wait_for("error[model_rate_limited]")
        chat.wait_for("/retry · /retry cancel")
        # the paused request no longer pins the exhausted model
        _press(chat, "/model e2e/spare-model", "\r", gap=0.15)
        chat.wait_for("Switched to e2e/spare-model.")
        _press(chat, "go on", "\r", gap=0.15)
        chat.wait_for("queued · go on")
        chat.send("\r")
        chat.wait_for("(done)", timeout=30)
        limited = [body for body in endpoint.chat_requests if body["model"] == "e2e-chat-model"]
        spare = [body for body in endpoint.chat_requests if body["model"] == "spare-model"]
        assert len(limited) == 2 and len(spare) == 1
        assert _user_texts(spare[0])[-3:] == ["original task", "continue", "go on"]
        screen = chat.screen_text()
        assert "model_recovery_pending" not in screen
        assert "❯ continue" in screen.splitlines() and "❯ go on" in screen.splitlines()
        _press(chat, "/exit", "\r", gap=0.15)
        assert chat.wait_exit() == 0
        rows = store.list_sessions()["sessions"]
        assert len(rows) == 1
        saved = store.load_session(rows[0].session_id)
        assert saved.pending is None and saved.turn_count == 1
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
            env=env, cwd=tmp_path, stdin=subprocess.DEVNULL, capture_output=True,
            check=False, timeout=15,
        )
        return result.returncode, json.loads(result.stdout)

    try:
        code, payload = run("run the tool and answer")
        assert code == 1 and payload["error"]["code"] == "model_quota_exhausted"
        details = payload["error"]["details"]
        sid = details["session_id"]
        assert details["recovery"]["kind"] == "budget"
        assert len(endpoint.chat_requests) == 2
        code, payload = run("--session", sid, "this should wait")
        assert code == 1 and payload["error"]["code"] == "model_recovery_pending"
        assert len(endpoint.chat_requests) == 2
        code, payload = run("--session", sid)
        assert code == 0
        assert details["files"] == payload["files"] == [{"path": "runs", "change": "created"}]
        assert list(store.show_session(sid)["turns"][0].files) == payload["files"]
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
