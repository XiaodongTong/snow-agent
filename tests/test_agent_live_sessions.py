"""Live sessions across a real creator, independent host and inline terminals."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from _platform_checks import assert_private
from snow_agent.core import agent_live as live
from snow_agent.core.agent_session_store import SessionStore
from test_agent_first_run_e2e import LocalEndpoints, PtyCli, _chat_env, _press, _sse_delta

pytestmark = pytest.mark.e2e


class Endpoint(LocalEndpoints):
    def __init__(self):
        self.release = threading.Event()
        super().__init__()

    def chat_stream_chunks(self, body):
        user = [m["content"] for m in body["messages"] if m["role"] == "user"][-1]
        yield _sse_delta({"content": f"started {user}\n\n"})
        if user.startswith("hold"):
            self.release.wait(25)
        yield _sse_delta({"content": f"result {user}"})
        yield _sse_delta({}, finish_reason="stop")
        yield "data: [DONE]\n\n"


@pytest.fixture
def provider(tmp_path, monkeypatch):
    model = Endpoint()
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    for key, value in _chat_env(tmp_path / "config", model).items():
        monkeypatch.setenv(key, value)
    try:
        yield model
    finally:
        model.release.set()
        model.stop()


def command(cwd: Path, *args, stdin=None):
    result = subprocess.run(
        [sys.executable, "-m", "snow_agent", "agent", "sessions", *args, "--json"],
        cwd=cwd,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=12,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    return json.loads(result.stdout)


def until(predicate):
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.04)
    raise AssertionError("Timed out waiting for session state")


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY")
def test_first_turn_background_exit_reconnect_and_reap(tmp_path, provider):
    sid = command(tmp_path, "create", stdin="hold one")["session_id"]
    assert_private(live.endpoint(sid), 0o600)
    until(lambda: SessionStore().get_session_meta(sid) is not None)
    meta = SessionStore().get_session_meta(sid)
    assert meta.title == "hold one" and meta.message_count == meta.turn_count == 0
    row = command(tmp_path, "list", "--cwd", str(tmp_path))["sessions"][0]
    assert row["live"] == "running" and row["session_id"] == sid
    assert not command(tmp_path, "list", "--cwd", str(tmp_path.parent))["sessions"]
    until(lambda: "started hold one" in live.request(sid, "show")["preview"])
    shown = command(tmp_path, "show", sid)
    assert "started hold one" in shown["session"]["preview"]
    assert shown["unfinished"]["state"] == "running" and not shown["turns"]
    for exit_by in ("ctrl_d", "slash_exit", "eof"):
        cli = PtyCli(["agent", "chat", "--session", sid], env={}, cwd=tmp_path)
        try:
            cli.wait_for("started hold one", timeout=10)
            if exit_by == "ctrl_d":
                _press(cli, "\x04", gap=0.15)
                cli.wait_for("Task still running", timeout=10)
                _press(cli, "y", gap=0.15)
            elif exit_by == "slash_exit":
                _press(cli, "/exit", "\r", gap=0.15)
                cli.wait_for("Task still running", timeout=10)
                _press(cli, "y", gap=0.15)
            else:
                cli.close_master()
            assert cli.wait_exit() == 0
        finally:
            cli.close()
        assert live.status(sid)["live"] == "running"
    assert command(tmp_path, "send", sid, "two")["accepted"]
    provider.release.set()
    until(lambda: not live.endpoint(sid).exists())
    saved = command(tmp_path, "show", sid)
    assert [t["reply_preview"] for t in saved["turns"]] == [
        "started hold one result hold one",
        "started two result two",
    ]
    assert not saved["session"]["active"] and len(provider.chat_requests) == 2
    assert not (tmp_path / "config" / "tasks.sqlite3").exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY")
def test_background_exit_modal_ctrl_c_stops_and_exits(tmp_path, provider):
    sid = command(tmp_path, "create", stdin="hold cancel")["session_id"]
    until(lambda: "started hold cancel" in live.request(sid, "show")["preview"])
    cli = PtyCli(["agent", "chat", "--session", sid], env={}, cwd=tmp_path)
    try:
        cli.wait_for("started hold cancel", timeout=10)
        cli.send_and_wait("\x04", "Task still running")
        # Esc cancels the dialog and keeps running.
        cli.send_and_wait("\x1b", "Message Snow")
        assert live.status(sid)["live"] == "running"
        # Opening again and pressing Ctrl+C stops the task and exits.
        cli.send_and_wait("\x04", "Task still running")
        _press(cli, "\x03", gap=0.15)
        assert cli.wait_exit() == 0
    finally:
        cli.close()
    until(lambda: not live.endpoint(sid).exists())
    saved = SessionStore().load_session(sid)
    assert saved.turn_count == 0 and saved.unfinished.state == "cancelled"
    cli = PtyCli(["agent", "chat", "--continue"], env={}, cwd=tmp_path)
    try:
        cli.wait_for("not committed", timeout=10)
        assert "started hold cancel" in cli.screen_text()
        assert live.status(sid)["title"] == "hold cancel" and len(provider.chat_requests) == 1
        _press(cli, "/resume " + sid, "\r", gap=0.15)
        _press(cli, "finish now", "\r", gap=0.15)
        cli.wait_for("result finish now", timeout=10)
        assert "session_not_found" not in cli.screen_text()
        _press(cli, "/exit", "\r", gap=0.15)
        assert cli.wait_exit() == 0
    finally:
        cli.close()
    until(lambda: not live.endpoint(sid).exists())
    saved = SessionStore().load_session(sid)
    assert saved.turn_count == 1 and saved.unfinished is None
    assert len(provider.chat_requests) == 2


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY")
def test_switch_during_local_turn_via_resume_and_follow_up(tmp_path, provider):
    sid = command(tmp_path, "create", stdin="hold remote")["session_id"]
    until(lambda: "started hold remote" in live.request(sid, "show")["preview"])
    cli = PtyCli(["agent", "chat"], env={}, cwd=tmp_path)
    try:
        cli.wait_for("Message Snow", timeout=10)
        _press(cli, "hold local", "\r", gap=0.15)
        cli.wait_for("started hold local", timeout=10)
        _press(cli, "/resume " + sid, "\r", gap=0.15)
        cli.wait_for("started hold remote", timeout=10)
        _press(cli, "followup", "\r", gap=0.15)
        cli.wait_for("queued · followup", timeout=10)
        assert live.status(sid)["queued"] == 1
        (original,) = set(live.discover(str(tmp_path))) - {sid}
        assert live.status(original)["live"] == "running"
        provider.release.set()
        cli.wait_for("result followup", timeout=10)
        assert "result hold local" not in cli.screen_text()
        _press(cli, "/exit", "\r", gap=0.15)
        assert cli.wait_exit() == 0
        until(lambda: not live.endpoint(sid).exists())
        assert SessionStore().load_session(sid).turn_count == 2
        until(lambda: not live.endpoint(original).exists())
        assert SessionStore().load_session(original).turn_count == 1
        assert len(provider.chat_requests) == 3
    finally:
        cli.close()


def test_multiple_clients_stop_and_paging(tmp_path, provider):
    first = live.create("hold first", cwd=str(tmp_path))["session_id"]
    second = live.create("hold second", cwd=str(tmp_path))["session_id"]
    assert_private(live.endpoint(first), 0o600)
    page = command(tmp_path, "list", "--limit", "1")
    after = page["pagination"]["next_cursor"]
    rest = command(tmp_path, "list", "--limit", "1", "--cursor", after)
    assert {s["session_id"] for s in page["sessions"] + rest["sessions"]} == {first, second}
    a, b = live.Attachment(first), live.Attachment(first)
    try:
        a.close()
        assert command(tmp_path, "stop", first)["accepted"]
        until(lambda: live.status(first)["live"] == "cancelled")
        assert command(tmp_path, "send", first, "retry")["accepted"]
        until(lambda: live.status(first)["turn_count"] == 1)
        assert live.status(first)["live"] == "finished"
        assert command(tmp_path, "stop", second)["accepted"]
        until(lambda: not live.endpoint(second).exists())
    finally:
        b.close()
    until(lambda: not live.endpoint(first).exists())


def test_watch_replays_answer_then_returns_without_stopping_owner(tmp_path, provider):
    sid = live.create("hold watch", cwd=str(tmp_path))["session_id"]
    until(lambda: live.request(sid, "show")["preview"])
    with subprocess.Popen(
        [sys.executable, "-m", "snow_agent", "agent", "sessions", "watch", sid],
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        text=True,
    ) as watcher:
        try:
            assert watcher.stdout.readline().strip() == "started hold watch"
        finally:
            provider.release.set()
        rest, _ = watcher.communicate(timeout=10)
        assert watcher.returncode == 0 and "result hold watch" in rest
    until(lambda: not live.endpoint(sid).exists())
    assert len(provider.chat_requests) == 1


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY")
def test_waiting_for_quota_shows_retry_and_stop_releases_host(tmp_path, provider):
    provider.chat_error = lambda: (
        429,
        {"Retry-After": "45"},
        {"error": {"code": "rate_limit_exceeded", "message": "Tokens per min (TPM)"}},
    )
    sid = live.create("waiting", cwd=str(tmp_path))["session_id"]
    try:
        until(lambda: live.status(sid)["live"] == "waiting")
        cli = PtyCli(["agent", "chat", "--session", sid], env={}, cwd=tmp_path)
        try:
            cli.wait_for("retry at", timeout=10)
            _press(cli, "\x04", gap=0.15)
            cli.wait_for("Task still running", timeout=10)
            _press(cli, "y", gap=0.15)
            assert cli.wait_exit() == 0
        finally:
            cli.close()
        assert live.status(sid)["live"] == "waiting"
    finally:
        live.request(sid, "stop")
    until(lambda: not live.endpoint(sid).exists())


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY")
def test_switch_between_two_hosts_via_resume_from_another_directory(tmp_path, provider):
    sid = command(tmp_path, "create", "--config", "config/models.yaml", "hold A")["session_id"]
    other = command(tmp_path, "create", "hold B")["session_id"]
    elsewhere = tmp_path / "another"
    elsewhere.mkdir()
    cli = PtyCli(["agent", "chat", "--session", sid], env={}, cwd=elsewhere)
    try:
        cli.wait_for("started hold A", timeout=10)
        _press(cli, "/resume " + other, "\r", gap=0.15)
        cli.wait_for("started hold B", timeout=10)
        assert live.status(sid)["live"] == "running"
        _press(cli, "/exit", "\r", gap=0.15)
        cli.wait_for("Task still running", timeout=10)
        _press(cli, "y", gap=0.15)
        assert cli.wait_exit() == 0
        assert live.status(other)["live"] == "running"
    finally:
        cli.close()
    provider.release.set()
    for target in (sid, other):
        until(lambda target=target: not live.endpoint(target).exists())
        assert SessionStore().load_session(target).turn_count == 1


@pytest.mark.parametrize("exit_by", ["eof", "ctrl_d"])
@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY")
def test_plain_chat_survives_terminal_and_can_be_attached_before_commit(
    tmp_path, provider, exit_by,
):
    cli = PtyCli(["agent", "chat"], env={}, cwd=tmp_path)
    try:
        cli.wait_for("Message Snow", timeout=10)
        _press(cli, "hold primary", "\r", gap=0.15)
        cli.wait_for("started hold primary", timeout=10)
        (sid,) = live.discover(str(tmp_path))
        if exit_by == "eof":
            cli.close_master()
        else:
            _press(cli, "\x04", gap=0.15)
            cli.wait_for("Task still running", timeout=10)
            _press(cli, "y", gap=0.15)
        assert cli.wait_exit() == 0
    finally:
        cli.close()
    assert live.status(sid)["live"] == "running"
    second = PtyCli(["agent", "chat", "--session", sid], env={}, cwd=tmp_path)
    try:
        second.wait_for("started hold primary", timeout=10)
        provider.release.set()
        second.wait_for("result hold primary", timeout=10)
        _press(second, "/exit", "\r", gap=0.15)
        assert second.wait_exit() == 0
    finally:
        second.close()
    until(lambda: not live.endpoint(sid).exists())
    assert SessionStore().load_session(sid).turn_count == 1
    assert len(provider.chat_requests) == 1


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY")
def test_created_session_full_chat_and_plan_card_reattach(tmp_path, provider):
    from test_agent_chat_inline_e2e import PlanQuestionEndpoints

    with (tmp_path / "config" / "models.yaml").open("a") as config:
        config.write("      - id: other-model\n")
    sid = live.create("hold created", cwd=str(tmp_path))["session_id"]
    cli = PtyCli(["agent", "chat", "--session", sid], env={}, cwd=tmp_path)
    try:
        cli.wait_for("started hold created", timeout=10)
        provider.release.set()
        cli.wait_for("result hold created", timeout=10)
        _press(cli, "/model e2e/other-model", "\r", gap=0.15)
        cli.wait_for("Switched to e2e/other-model.", timeout=10)
        assert live.status(sid)["model_id"] == "e2e/other-model"
        _press(cli, "/buddy", "\r", gap=0.15)
        cli.wait_for("enabled", timeout=10)
        _press(cli, "/ask explain", "\r", gap=0.15)
        cli.wait_for("result explain", timeout=10)
        _press(cli, "/buddy", "\r", gap=0.15)
        cli.wait_for("disabled", timeout=10)
        provider.chat_requests.clear()
        provider.chat_stream_chunks = PlanQuestionEndpoints.chat_stream_chunks.__get__(provider)
        _press(cli, "\x1b[Z", gap=0.2)
        cli.wait_for("· plan", timeout=10)
        _press(cli, "which storage", "\r", gap=0.15)
        cli.wait_for("❯ SQLite", timeout=10)
        cli.close_master()
        assert cli.wait_exit() == 0
    finally:
        cli.close()
    assert live.status(sid)["live"] == "running"
    cli = PtyCli(["agent", "chat", "--session", sid], env={}, cwd=tmp_path)
    try:
        cli.wait_for("❯ SQLite", timeout=10)
        assert len(provider.chat_requests) == 1
        assert provider.chat_requests[0]["model"] == "other-model"
        _press(cli, "\x1b[B", "\r", gap=0.2)
        cli.wait_for("Chose Redis.", timeout=10)
        _press(cli, "/exit", "\r", gap=0.15)
        assert cli.wait_exit() == 0
    finally:
        cli.close()
    until(lambda: not live.endpoint(sid).exists())
    assert SessionStore().load_session(sid).turn_count == 2


@pytest.mark.parametrize("automatic", [True, False])
def test_buddy_stream_and_final_render_leave_main_chat_interactive(
    tmp_path, provider, monkeypatch, automatic,
):
    from tests._agent_tui_harness import transcript, wait_until

    from snow_agent.core.agent_runtime import RuntimeSpec
    from snow_agent.core.chat_connection import ChatConnection
    from snow_agent.entrypoints.agent_tui.transcript import TranscriptWriter
    from snow_agent.entrypoints.tui import AgentTuiApp

    rendering, finish = threading.Event(), threading.Event()
    render = TranscriptWriter._render_markdown

    def slow_render(writer, source):
        if source == "buddy-end":
            rendering.set()
            assert finish.wait(10)
        return render(writer, source)

    def chunks(body):
        user = next(m["content"] for m in reversed(body["messages"]) if m["role"] == "user")
        if user.startswith("{"):
            yield _sse_delta({"content": "1" if json.loads(user)["user"] == "first" else "0"})
        elif user == "explain" or user.startswith("Buddy automatic follow-up"):
            for _ in range(100):
                yield _sse_delta({"content": "long answer\n"})
            provider.release.wait(15)
            yield _sse_delta({"content": "buddy-end"})
        else:
            yield _sse_delta({"content": "reply " + user})
        yield _sse_delta({}, finish_reason="stop")
        yield "data: [DONE]\n\n"

    provider.chunk_pause = 0
    provider.chat_stream_chunks = chunks
    monkeypatch.setattr(TranscriptWriter, "_render_markdown", slow_render)

    async def scenario():
        connection = ChatConnection(RuntimeSpec(cwd=tmp_path))
        app = AgentTuiApp(runtime=connection)
        async with app.run_test(size=(96, 30)) as pilot:
            try:
                app.execute_command("/buddy")
                app._input.set_draft("first" if automatic else "/ask explain")
                await pilot.press("enter")
                await wait_until(lambda: "answering" in str(app._side.view.content), pilot, 10)
                await pilot.press("n", "x", "backspace", "o", "w", "enter")
                await wait_until(lambda: "reply now" in transcript(app), pilot)
                assert "long answer" not in transcript(app)
                provider.release.set()
                await wait_until(rendering.is_set, pilot)
                # A slow final layout must stall neither the keyboard nor the host event reader.
                await pilot.press("n", "e", "x", "t", "enter")
                await wait_until(lambda: "reply next" in transcript(app), pilot)
                await pilot.press("a", "c", "left")
                finish.set()
                await wait_until(lambda: not app._side.active, pilot)
                assert app._input.has_focus and app._input.cursor_location == (0, 1)
                assert app._input.text == "ac"
                text = transcript(app)
                assert text.count("buddy-end") == 1 and text.count("long answer") == 100
                assert ("/ask mentor explain" in text) is not automatic
            finally:
                provider.release.set()
                finish.set()

    asyncio.run(scenario())


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY")
def test_new_and_resume_both_keep_original_hosts_and_queues(tmp_path, provider):
    cli = PtyCli(["agent", "chat"], env={}, cwd=tmp_path)
    try:
        cli.wait_for("Message Snow", timeout=10)
        _press(cli, "hold first", "\r", gap=0.15)
        cli.wait_for("started hold first", timeout=10)
        (first,) = live.discover(str(tmp_path))
        _press(cli, "queued in A", "\r", gap=0.15)
        until(lambda: live.status(first)["queued"] == 1)
        _press(cli, "/new", "\r", gap=0.15)
        until(lambda: len(live.discover(str(tmp_path))) == 2)
        (second,) = set(live.discover(str(tmp_path))) - {first}
        assert [row["session_id"] for row in command(tmp_path, "list")["sessions"]] == [first]
        # The PTY sends no cursor reports. Wait for the fallback scroll before Enter.
        cli.wait_for_raw(re.compile(rb"\x1b\[39A\r"))
        _press(cli, "hold second", "\r", gap=0.15)
        cli.wait_for("started hold second", timeout=10)
        before = len(cli.raw_output())
        _press(cli, "/resume " + first, "\r", gap=0.15)
        cli.wait_for("started hold first", after=before, timeout=10)
        cli.wait_for("queued · queued in A", after=before, timeout=10)
        cli.close_master()
        assert cli.wait_exit() == 0
        for sid in (first, second):
            assert live.status(sid)["live"] == "running"
    finally:
        cli.close()
    provider.release.set()
    until(lambda: not live.discover(str(tmp_path)))
    assert SessionStore().load_session(first).turn_count == 2
    assert SessionStore().load_session(second).turn_count == 1
    assert len(provider.chat_requests) == 3
