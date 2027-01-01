"""Clipboard to editor, model wire formats, persistence and recall."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import subprocess
from dataclasses import replace

import pytest
from PIL import Image
from textual import events

from _agent_tui_harness import (
    FakeTuiSession,
    WaitCancel,
    make_app,
    make_entries,
    press_enter_and_finish,
    transcript,
    wait_until,
)
from snow_agent.core import chat_wire
from snow_agent.core.agent_context import message_tokens
from snow_agent.core.agent_events import TurnFinished
from snow_agent.core.agent_evidence import EvidencePolicy
from snow_agent.core.agent_goal import GoalBudget, GoalCriteria, build_initial_goal_prompt
from snow_agent.core.agent_images import ImagePart, ImagePrompt, ImageSpan, images_of
from snow_agent.core.agent_loop import AgentSession
from snow_agent.core.agent_recovery import PendingRequest, Recovery, decode_pending, encode_pending
from snow_agent.core.agent_session_codec import (
    deserialize_message,
    message_to_public_dict,
    new_session_id,
    serialize_message,
)
from snow_agent.core.agent_session_store import SessionStore
from snow_agent.core.agent_summary import Checkpoint
from snow_agent.core.agent_tools import WorkspaceTools
from snow_agent.core.errors import SnowError
from snow_agent.core.model_adapter import (
    AnthropicModelAdapter,
    OpenAIModelAdapter,
    OpenAIResponsesModelAdapter,
)
from snow_agent.core.model_messages import TextPart, neutral_user_message
from snow_agent.entrypoints.agent_tui import clipboard
from snow_agent.entrypoints.agent_tui import input as chat_input
from snow_agent.entrypoints.agent_tui.goal_commands import parse_goal_command
from snow_agent.entrypoints.agent_tui.terminal import ImeAwareXTermParser
from test_agent_compaction import response_bytes
from test_agent_context import ANSWER, ENTRY, _run
from test_model_stream_transport import _loopback, _QuietHandler

PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="


def _image(number):
    return ImagePart(number, PNG)


def _chat(tmp_path, monkeypatch, script):
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, script)
    monkeypatch.setattr(chat_input, "read_image", _image)
    return make_app(tmp_path, {first.id: session}, first, second), session


def test_paste_select_remove_undo_submit_and_recall(tmp_path, monkeypatch):
    app, session = _chat(tmp_path, monkeypatch, [[TurnFinished("ok", ())]])
    assert [e.key for e in ImeAwareXTermParser().feed("\x16\x1b[118;9u")] == ["ctrl+v", "super+v"]

    async def run():
        async with app.run_test() as pilot:
            box = app._input
            await pilot.press("ctrl+v", "super+v", "ctrl+v")
            assert box.text == "[Image #1] [Image #2] [Image #3]"
            assert not session.turn_texts
            await pilot.press("left")
            assert box.selected_text == "[Image #3]"
            await pilot.press("left")
            assert box.cursor_location == (0, 21) and not box.selected_text
            await pilot.press("right")
            assert box.selected_text == "[Image #3]"
            await pilot.press("left", "left", "left", "left", "left")
            assert box.selected_text == "[Image #1]"
            await pilot.press("right", "right", "delete")
            assert box.text == "[Image #1] [Image #3]"
            assert [s.image.number for s in box.images] == [1, 3]
            await pilot.press("ctrl+z")
            assert box.selected_text == "[Image #2]" and len(box.images) == 3
            await pilot.press("x", "end", "backspace")
            assert box.text == "[Image #1] x " and len(box.images) == 1
            await pilot.press("ctrl+u", "ctrl+y")
            assert box.text == "[Image #1] x " and len(box.images) == 1
            await press_enter_and_finish(app, pilot)
            assert neutral_user_message(session.turn_texts[0]).parts == (_image(1), TextPart(" x "))
            assert "[Image #1]" in transcript(app) and PNG not in transcript(app)
            await pilot.press("up", "home", "delete")
            assert box.text == " x " and not box.images
            app.post_message(events.Paste("[Image #1]"))
            await wait_until(lambda: box.text.startswith("[Image #1]"), pilot)
            assert not images_of(box.draft)
            await pilot.press("backspace")
            assert box.text == "[Image #1 x "

    asyncio.run(run())


def test_multiline_range_edits_and_queue_keep_exact_attachments(tmp_path, monkeypatch):
    app, session = _chat(tmp_path, monkeypatch, [[WaitCancel()]])

    async def run():
        async with app.run_test(size=(36, 20)) as pilot:
            box = app._input
            await pilot.press("ctrl+v", "enter")
            await wait_until(lambda: session.running, pilot)
            assert neutral_user_message(session.turn_texts[0]).parts == (_image(1),)
            box.set_draft("中文\ncompare ")
            await pilot.press("ctrl+v", "ctrl+v", "home", "shift+enter", "end")
            assert box.draft == "中文\n\ncompare [Image #2] [Image #3]"
            await pilot.press("ctrl+w")
            assert "#3" not in box.draft and len(box.images) == 1
            await pilot.press("ctrl+y", "ctrl+n")
            assert not box.images
            await pilot.press("up")
            assert [s.image.number for s in box.images] == [2, 3]
            await pilot.press("ctrl+c")
            await wait_until(lambda: not app.turn_running, pilot)
            await pilot.press("end", "ctrl+c", "up")
            assert [s.image.number for s in box.images] == [2, 3]

    asyncio.run(run())


def test_paste_failure_does_not_change_draft(tmp_path, monkeypatch):
    app, _ = _chat(tmp_path, monkeypatch, [])

    def fail(number):
        raise clipboard.ClipboardError("Clipboard unavailable.")

    monkeypatch.setattr(chat_input, "read_image", fail)

    async def run():
        async with app.run_test() as pilot:
            await pilot.press("a", "ctrl+v")
            assert app._input.draft == "a"
            assert "Clipboard unavailable." in transcript(app)

    asyncio.run(run())


def test_clipboard_adapter(monkeypatch):
    def result(stdout, status=0):
        monkeypatch.setattr(
            subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], status, stdout)
        )

    monkeypatch.setattr(clipboard, "_command", lambda: ["xclip"])
    result(base64.b64decode(PNG))
    assert clipboard.read_image(7) == _image(7)
    result(b"")
    assert clipboard.read_image(1) is None
    result(b"not a png")
    with pytest.raises(clipboard.ClipboardError, match="Invalid"):
        clipboard.read_image(2)
    result(b"", 2)
    with pytest.raises(clipboard.ClipboardError, match="64 MiB"):
        clipboard.read_image(2)


def test_paste_and_read_share_one_normalized_attachment(tmp_path, monkeypatch):
    path = tmp_path / "pasted-image-123.png"
    Image.new("RGB", (2400, 900)).save(path, compress_level=0)
    raw = path.read_bytes()
    assert len(raw) > 5 * 1024 * 1024
    monkeypatch.setattr(clipboard.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(clipboard, "_command", lambda: ["xclip"])
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], 0, raw)
    )
    tools = WorkspaceTools(tmp_path)
    assert tools.execute("Read", {"file_path": path.name})["ok"]
    (image,) = tools.take_last_images()
    assert clipboard.read_image(1) == clipboard.read_terminal_image(1, path) == image
    assert (image.width, image.height, image.media_type) == (2000, 750, "image/jpeg")
    text = ImagePrompt(image.label, (ImageSpan(0, image),))
    restored = chat_wire.unpack(chat_wire.pack(text))
    assert images_of(restored) == images_of(text)
    message = neutral_user_message(restored)
    assert deserialize_message(serialize_message(message)) == message
    pending = PendingRequest(Recovery("minute"), (message,), (), text, "auto")
    assert decode_pending(encode_pending(pending)).messages == (message,)


def test_restore_recovery_summary_and_public_history(tmp_path):
    text = ImagePrompt("看[Image #2]图", (ImageSpan(1, _image(2)),))
    message = neutral_user_message(text)
    assert PNG not in repr(message)
    store = SessionStore(tmp_path)
    sid = new_session_id()
    store.commit_turn(
        session_id=sid,
        cwd=str(tmp_path),
        model_id=ENTRY.id,
        thinking=None,
        user_text=text,
        reply="done",
        files=(),
        delta_messages=(message, ANSWER),
    )
    history = store.load_session(sid).messages
    assert history[0] == message and history[0]["content"] == text
    public = json.dumps(message_to_public_dict(history[0]))
    assert "[Image #2]" in public and PNG not in public
    assert EvidencePolicy().project(history, 0).text == text
    assert message_tokens(message) < len(PNG)
    summary = Checkpoint(2, "summary").prefix(history)[0]
    assert _image(2) in summary.parts and text in summary["content"]
    pending = PendingRequest(Recovery("minute"), (message,), (), text, "auto")
    assert decode_pending(encode_pending(pending)).messages == (message,)
    with pytest.raises(SnowError, match="Invalid image"):
        deserialize_message(serialize_message(message).replace(PNG, "invalid"))
    goal = ImagePrompt("start --max-rounds 3  " + text, (ImageSpan(23, _image(2)),))
    objective = parse_goal_command(goal).objective
    prompt = build_initial_goal_prompt(objective, GoalCriteria(), GoalBudget())
    assert _image(2) in neutral_user_message(prompt).parts


@pytest.mark.parametrize(
    "protocol,adapter",
    [
        ("chat", OpenAIModelAdapter),
        ("responses", OpenAIResponsesModelAdapter),
        ("messages", AnthropicModelAdapter),
    ],
)
def test_image_wire(tmp_path, monkeypatch, protocol, adapter):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    requests = []

    class Handler(_QuietHandler):
        def do_POST(self):
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.reply(200, "text/event-stream", response_bytes(protocol, "ok"))

    prompt = ImagePrompt("a[Image #2]b", (ImageSpan(1, _image(2)),))
    with _loopback(Handler) as url:
        entry = replace(
            ENTRY,
            base_url=url + "/v1",
            protocol="anthropic" if protocol == "messages" else "openai",
        )
        session = AgentSession(entry, WorkspaceTools(tmp_path))
        session._adapter = adapter(entry)
        assert isinstance(_run(session, prompt)[-1], TurnFinished)
    (request,) = requests
    blocks = request["input" if protocol == "responses" else "messages"][-1]["content"]
    assert [blocks[0]["text"], blocks[2]["text"]] == ["a", "b"]
    url = "data:image/png;base64," + PNG
    if protocol == "messages":
        assert blocks[1] == {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": "image/png",
                "data": PNG,
            },
        }
    elif protocol == "responses":
        assert blocks[1] == {"type": "input_image", "image_url": url}
    else:
        assert blocks[1] == {"type": "image_url", "image_url": {"url": url}}


def test_image_request_rejection_suggests_vision_model(tmp_path, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")

    class Handler(_QuietHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.reply(400, "application/json", b'{"error":{"message":"unsupported image"}}')

    with _loopback(Handler) as url:
        entry = replace(ENTRY, base_url=url + "/v1")
        session = AgentSession(entry, WorkspaceTools(tmp_path))
        prompt = ImagePrompt("[Image #1]", (ImageSpan(0, _image(1)),))
        failure = _run(session, prompt)[-1]
        assert failure.code == "model_request_failed"
        assert "image input" in failure.next_steps[0]
        assert PNG not in repr(failure)
        assert not session.conversation_history


def test_terminal_png_detection_is_limited_to_temporary_image_pastes(tmp_path, monkeypatch):
    monkeypatch.setattr(clipboard.tempfile, "gettempdir", lambda: str(tmp_path))
    folder = tmp_path / "test folder"
    folder.mkdir()
    image = folder / "pasted-image-20261219-002644-40EB230D-3C26-4053-A40F-459D9B3407C9.png"
    image.write_bytes(base64.b64decode(PNG))
    for text in (str(image), f"'{image}' ", f'"{image}"', image.as_uri()):
        assert clipboard.terminal_image_path(text) == image
    assert clipboard.read_terminal_image(1, image) == _image(1)
    for text in (
        str(folder / "design.png"),
        str(tmp_path.parent / image.name),
        f"look at {image}",
        f"{image}\nmore",
        f"{image} {image}",
    ):
        assert clipboard.terminal_image_path(text) is None
    link = folder / "pasted-image-link.png"
    link.symlink_to(image)
    with pytest.raises(clipboard.ClipboardError):
        clipboard.read_terminal_image(1, link)
    image.unlink()
    with pytest.raises(clipboard.ClipboardError):
        clipboard.read_terminal_image(1, image)


@pytest.mark.e2e
@pytest.mark.skipif(os.name != "posix", reason="the PTY harness is POSIX-only")
def test_pty_terminal_image_path_becomes_attachment_before_sending(tmp_path):
    from test_agent_first_run_e2e import LocalEndpoints, PtyCli, _chat_env

    endpoints = LocalEndpoints()
    env = _chat_env(tmp_path / "config", endpoints)
    env["TMPDIR"] = str(tmp_path)
    folder = tmp_path / "EBBCAD6C-477A-4AAF-B1CF-BFD081FBC907-65575-000068CFE5FC7AF0"
    folder.mkdir()
    image = folder / "pasted-image-20261219-002644-40EB230D-3C26-4053-A40F-459D9B3407C9.png"
    image.write_bytes(base64.b64decode(PNG))
    cli = PtyCli(["agent", "chat"], env=env, cwd=tmp_path)
    try:
        cli.wait_for("❯")
        cli.send_and_wait(f"\x1b[200~{image}\x1b[201~", "[Image #1]")
        cli.send_and_wait(str(image), "[Image #1] [Image #2]")
        assert not endpoints.chat_requests
        image.unlink()
        cli.send_and_wait("inspect", "[Image #2]inspect")
        cli.send("\r")
        cli.wait_for("(done)", timeout=10)
        (request,) = endpoints.chat_requests
        content = request["messages"][-1]["content"]
        urls = [p["image_url"]["url"] for p in content if p["type"] == "image_url"]
        assert urls == ["data:image/png;base64," + PNG] * 2
        assert content[-1]["text"] == "inspect"
        assert image.name not in json.dumps(request)
        assert PNG not in cli.screen_text() and image.name not in cli.screen_text()
        cli.send_and_wait("/exit", "❯ /exit")
        cli.send("\r")
        assert cli.wait_exit(timeout=10) == 0
    finally:
        cli.close()
        endpoints.stop()
