"""Inline chat TUI over a real pseudo-terminal and a real terminal emulator.

The inline TUI prints the conversation into the terminal's normal buffer so
the terminal's own scrollback owns the history; only a small live region
belongs to the app. Pilot tests cannot see terminal bytes, so this module
drives ``python -m snow_agent agent chat`` as a real process and asserts the
raw byte stream itself - no alternate screen, no motion mouse tracking, transcript
order for a streamed turn with a real tool call, the view switches, the
screen reset of /clear and /new, the inline model popup, clean exit
sequences and EOF disconnect, an idle chat writing nothing while the draft
cursor stays drawn, a running turn reaching a terminal that reports
synchronized output as whole updates that each end with the cursor back on
the input row - plus, via
a private tmux server, the user-visible scrollback contract: shell lines
printed before the chat stay above the banner, earlier turns stay
recoverable from scrollback after they scrolled off the visible pane, the
live region keeps the last rows, the shell prompt follows the last
transcript line after exit, and /new moves the screen into the scrollback
once and whole before the banner reopens at the top.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pytest

if os.name == "posix":
    import fcntl
    import termios
from rich.cells import cell_len

from snow_agent.core.agent_session_store import SessionStore
from snow_agent.core.model_messages import NeutralMessage, TextPart, neutral_user_message
from test_agent_first_run_e2e import (
    LocalEndpoints,
    PtyCli,
    _chat_env,
    _key_caret,
    _press,
    _sse_delta,
)

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(os.name != "posix", reason="the PTY harness is POSIX-only"),
]

#: CSI/OSC/charset escapes incl. intermediates (``>1u``, ``?2026$p``, ``6n``).
_ANSI_BYTES_RE = re.compile(
    rb"\x1b\[[0-9;:<=>?!\"'$ ]*[a-zA-Z@`^]"
    rb"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    rb"|\x1b[()][0-9A-Za-z]"
    rb"|\x1b[=>]"
)

_CTRL_C = "\x03"
_CTRL_O = "\x0f"
_SESSION_REDRAW = b"\x1b[2J\x1b[3J\x1b[H"
_CTRL_T = "\x14"
_ESC = "\x1b"

#: An idle region frame in the plain stream: the composer's lower border is
#: followed directly by the context row, because the activity row takes no
#: row while nothing is going on.
_IDLE_FRAME_RE = re.compile(r"(?m)^─+\n(?=[^\n]*/workspace)")


def _live_rule(cols: int) -> str:
    """Composer rules stop one cell short of the terminal width.

    A cell in the last column marks the row soft-wrapped. Resize then joins
    that row with the prompt, so the old prompt stays on screen.
    """
    return "─" * max(1, cols - 1)

#: The draft cursor as the region renders it: the prompt and its padding, the
#: draft up to the cursor, then reverse video on the cursor cell. The
#: terminal's own cursor stays hidden, so this block is the cursor seen.
_INPUT_CURSOR_RE = (
    rb"\xe2\x9d\xaf(?:\x1b\[[0-9;]*m| ){1,8}%s(?:\x1b\[[0-9;]*m)*\x1b\[7;[0-9;]*m"
)

#: An idle chat must not write: every inline frame parks the terminal cursor
#: on the region's top-left before it returns to the input row, and a terminal
#: draws the IME composition where its cursor is. Once the raw stream held
#: still this long it counts as settled; it must then stay byte-for-byte
#: unchanged for this long (four blink periods of the TextArea default).
_IDLE_SETTLE_SECONDS = 0.6
_IDLE_WINDOW_SECONDS = 2.0

_EXIT_TAIL_SEQUENCES = (
    b"\x1b[?2004l",  # bracketed paste off
    b"\x1b[<u",  # Kitty keyboard protocol pop
    b"\x1b[>4m",  # xterm modifyOtherKeys reset
    b"\x1b[?25h",  # cursor shown
    b"\x1b[?1004l",  # focus events off
)

#: Sequences the inline stream must never emit: no alternate screen, no
#: mouse reporting of any kind (clicks included: while it is on the terminal
#: stops selecting text and scrolling its scrollback), no Kitty
#: REPORT_ALL_KEYS push. The screen is never erased and the cursor never
#: homes: even /new and /clear only scroll rows into the scrollback with
#: relative cursor moves, which an erase would drop or store twice.
_FORBIDDEN_SEQUENCES = (
    b"\x1b[?1049h",
    b"\x1b[?1049l",
    b"\x1b[?1000h",
    b"\x1b[?1006h",
    b"\x1b[?1002h",
    b"\x1b[?1003h",
    b"\x1b[?1015h",
    b"\x1b[>25u",
    b"\x1b[2J",
    b"\x1b[H",
)

#: Synchronized output (DEC mode 2026). Between both markers a terminal
#: presents the bytes as one update and keeps showing the cursor it had at
#: the first one, so the IME composition never follows a frame through the
#: region's top-left. A terminal that never answered the mode query must not
#: be sent either marker; one whole update is a block from marker to marker.
_SYNC_BEGIN = b"\x1b[?2026h"
_SYNC_END = b"\x1b[?2026l"
_SYNC_BLOCK_RE = re.compile(rb"\x1b\[\?2026h(.*?)\x1b\[\?2026l", re.S)

#: Status-row badges of the two view switches (the hint row spells the keys
#: differently: ``ctrl+t final-only`` has no middle dot).
_TOOL_DETAIL_BADGE = "· tool-detail"
_FINAL_ONLY_BADGE = "· final-only"
#: The opened thinking segment and the opened tool row inside an expanded
#: ActivityGroup as the region renders them (one source line per row).
_OPENED_ROW_RE = re.compile(
    r"▾ thinking *\n *│ +thinking line one\. *\n *│ +thinking line two\."
)
_OPENED_TOOL_RE = re.compile(
    r"✓ Write answer\.md · created \+1.*\n *│ +│ 1 \+ created by the inline e2e turn"
)
#: /clear and /new on a terminal that answers no cursor position report (a
#: bare PTY): the live region is blanked, the whole 40-row screen scrolls
#: into the scrollback one line feed per row, and the cursor returns to the
#: top row with a relative move (CR stripped: the pty turns each LF into CRLF).
_WHOLE_SCREEN_SCROLL = b"\x1b[39B" + b"\n" * 40 + b"\x1b[39A"
_BANNER_TITLE = "snow-agent "
_EXIT_PROMPT = "Press ctrl+c again to quit."
_MODEL_PICKER_TITLE = "Select model"
_MODEL_PICKER_HINT = "↑/↓ select · enter confirm · esc cancel"

#: One scripted first turn: reasoning deltas, a real Write tool call, then a
#: Markdown answer with a fenced code block; later turns echo the user text.
_TURN_MESSAGE = "write a file then summarize"
_TURN_ORDER_MARKERS = (
    "❯ " + _TURN_MESSAGE,
    "thinking line two.",
    "✓ Write answer.md · created +1",
    "Here is the summary.",
    "Key points",
    "the workspace now holds one new file",
    "╭─ python",
    "│ print('inline e2e code')",
    "╰─",
    "  │ A  answer.md",
    "Total time: ",
)


class ScriptedTurnEndpoints(LocalEndpoints):
    """Echo server whose first turn streams thinking, a tool call and Markdown."""

    def chat_stream_chunks(self, body: dict) -> list[str]:
        turn = len(self.chat_requests)
        if turn == 1:
            write_args = json.dumps(
                {"path": "answer.md", "content": "created by the inline e2e turn"}
            )
            return [
                _sse_delta({"reasoning_content": "thinking line one.\n"}),
                _sse_delta({"reasoning_content": "thinking line two.\n"}),
                _sse_delta(
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call-inline-e2e-1",
                                "type": "function",
                                "function": {"name": "Write", "arguments": write_args},
                            }
                        ]
                    }
                ),
                _sse_delta({}, finish_reason="tool_calls"),
                "data: [DONE]\n\n",
            ]
        if turn == 2:
            texts = (
                "Here is the summary.\n\n",
                "## Key points\n\n",
                "- the workspace now holds one new file\n\n",
                "```python\n",
                "print('inline e2e code')\n",
                "```\n\n",
                "All done.",
            )
            return [_sse_delta({"content": text}) for text in texts] + [
                _sse_delta({}, finish_reason="stop"),
                "data: [DONE]\n\n",
            ]
        return super().chat_stream_chunks(body)


def _stripped(raw: bytes) -> str:
    """A raw byte stream with escape sequences and CR stripped."""
    stripped = _ANSI_BYTES_RE.sub(b"", raw).replace(b"\r", b"")
    return stripped.decode("utf-8", "replace")


def _plain(cli: PtyCli) -> str:
    """The accumulated raw stream with escape sequences and CR stripped."""
    return _stripped(cli.raw_output())


def _assert_no_screen_takeover(raw: bytes, *, synchronized: bool = False) -> None:
    """The stream never takes over the screen and pushes Kitty flag 1 once."""
    for forbidden in _FORBIDDEN_SEQUENCES:
        assert forbidden not in raw, f"raw stream contains {forbidden!r}"
    if not synchronized:
        for marker in (_SYNC_BEGIN, _SYNC_END):
            assert marker not in raw, (
                f"a terminal that never reported mode 2026 was sent {marker!r}"
            )
    kitty_pushes = raw.count(b"\x1b[>1u")
    assert kitty_pushes == 1, f"expected exactly one Kitty CSI >1u push, got {kitty_pushes}"


def _assert_synchronized_updates(raw: bytes) -> list[bytes]:
    """Every update is one whole block and no marker sits outside one; the blocks."""
    blocks = _SYNC_BLOCK_RE.findall(raw)
    rest = _SYNC_BLOCK_RE.sub(b"", raw)
    assert _SYNC_BEGIN not in rest and _SYNC_END not in rest, (
        "a synchronized-output marker lies outside one complete update"
    )
    return blocks


def _wait_plain(cli: PtyCli, needle: str, *, timeout: float = 30.0) -> str:
    """Poll the raw stream until ``needle`` appears; returns the plain stream."""
    deadline = time.monotonic() + timeout
    plain = _plain(cli)
    while time.monotonic() < deadline and cli.proc.poll() is None:
        plain = _plain(cli)
        if needle in plain:
            return plain
        time.sleep(0.1)
    plain = _plain(cli)
    assert needle in plain, f"{needle!r} never appeared in the stream; tail:\n{plain[-1500:]}"
    return plain


def _wait_plain_after(
    cli: PtyCli, needle: str | re.Pattern[str], after: int, *, timeout: float = 15.0
) -> int:
    """First position of ``needle`` beyond ``after`` in the plain stream."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        plain = _plain(cli)
        if isinstance(needle, str):
            position = plain.find(needle, after)
        else:
            found = needle.search(plain, after)
            position = found.start() if found else -1
        if position >= 0:
            return position
        time.sleep(0.1)
    raise AssertionError(
        f"{needle!r} not re-rendered beyond position {after} within {timeout}s"
    )


def _wait_chat_requests(endpoints: LocalEndpoints, count: int, *, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if len(endpoints.chat_requests) >= count:
            return
        time.sleep(0.1)
    raise AssertionError(f"only {len(endpoints.chat_requests)} chat requests arrived; want {count}")


def _submit(cli: PtyCli, text: str) -> None:
    """Wait until the draft is rendered before sending standalone Enter."""
    cli.wait_for("❯")
    cli.send_and_wait(text, f"❯ {text}")
    cli.send("\r")


def _assert_clean_exit_tail(raw: bytes, *, synchronized: bool = False) -> None:
    _assert_no_screen_takeover(raw, synchronized=synchronized)
    tail = raw[-500:]
    for sequence in _EXIT_TAIL_SEQUENCES:
        assert sequence in tail, f"exit tail misses {sequence!r}; got {tail!r}"


def _settled_length(cli: PtyCli) -> int:
    """Stream length once the raw stream held still for ``_IDLE_SETTLE_SECONDS``.

    A stream that keeps changing gives up after three seconds, so it is the
    caller's silence window - not this wait - that reports a chatty idle.
    """
    deadline = time.monotonic() + 3.0
    length = len(cli.raw_output())
    quiet_since = time.monotonic()
    while time.monotonic() < deadline:
        time.sleep(0.05)
        current = len(cli.raw_output())
        if current != length:
            length, quiet_since = current, time.monotonic()
        elif time.monotonic() - quiet_since >= _IDLE_SETTLE_SECONDS:
            break
    return length


def _assert_idle_silence(cli: PtyCli) -> int:
    """No bytes reach the terminal while the chat idles; returns the stream length."""
    settled = _settled_length(cli)
    time.sleep(_IDLE_WINDOW_SECONDS)
    extra = cli.raw_output()[settled:]
    assert not extra, (
        f"the idle chat wrote {len(extra)} bytes in {_IDLE_WINDOW_SECONDS}s: every "
        "frame carries the terminal cursor, and with it the IME composition, to "
        f"the region's top-left; tail:\n{extra[-400:]!r}"
    )
    return settled


def test_inline_startup_bytes_and_clean_exit(tmp_path: Path) -> None:
    """Startup contract of the raw stream, then a clean /exit exit tail.

    The banner prints before the first region frame; the stream
    never enters the alternate screen, never enables motion mouse tracking, never
    clears the normal buffer, pushes Kitty disambiguate flag 1 exactly once,
    and quitting restores bracketed paste / Kitty / cursor / focus state.
    """
    endpoints = LocalEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cli = PtyCli(["agent", "chat"], env=_chat_env(config_dir, endpoints), cwd=workspace)
    try:
        _wait_plain_after(cli, _IDLE_FRAME_RE, 0)
        raw = cli.raw_output()
        _assert_no_screen_takeover(raw)
        plain = _plain(cli)
        banner_position = plain.find("snow-agent ")
        model_position = plain.find("e2e-chat-model", banner_position)
        frame = _IDLE_FRAME_RE.search(plain, model_position)
        assert 0 <= banner_position < model_position and frame is not None
        frame_position = frame.start()
        # neither the banner nor the activity row advertises commands or help
        assert "/ commands" not in plain and "? help" not in plain
        assert "e2e/" not in plain  # the banner names the model, not its provider
        assert "/workspace" in plain[:frame_position]
        assert "/workspace" in plain[frame_position:]

        _submit(cli, "/exit")
        exit_code = cli.wait_exit(timeout=10)
        assert exit_code == 0, f"/exit ended with {exit_code}"
        _assert_clean_exit_tail(cli.raw_output())
    finally:
        cli.close()
        endpoints.stop()


def test_inline_idle_stream_is_silent_and_the_cursor_stays_drawn(tmp_path: Path) -> None:
    """An idle chat writes nothing, and the draft cursor is steady.

    Every inline frame moves the terminal cursor to the region's top-left
    before it lands back on the input row, and a terminal draws the IME
    composition where its cursor is: a blinking draft cursor repainted the
    region twice a second and the composition flickered up there. After the
    first frame settles the raw stream must not grow. The cursor block is
    drawn in the first frame, one keystroke redraws the input row with the
    block on the new cursor cell, and the stream falls silent again.
    """
    endpoints = LocalEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cli = PtyCli(["agent", "chat"], env=_chat_env(config_dir, endpoints), cwd=workspace)
    try:
        cli.wait_for("/workspace")
        _wait_plain_after(cli, _IDLE_FRAME_RE, 0)  # the banner names /workspace too
        settled = _assert_idle_silence(cli)
        first_frame = cli.raw_output()[:settled]
        assert re.search(_INPUT_CURSOR_RE % b"", first_frame), (
            "the first frame drew no cursor block on the first draft cell"
        )

        _press(cli, "a", gap=0.2)
        typed = _settled_length(cli)
        keystroke_frame = cli.raw_output()[settled:typed]
        assert keystroke_frame, "the keystroke produced no frame"
        assert re.search(_INPUT_CURSOR_RE % b"a", keystroke_frame), (
            f"the input row after 'a' drew no cursor block behind it:\n{keystroke_frame!r}"
        )
        _assert_idle_silence(cli)  # a draft does not bring the blink back

        _press(cli, "\x7f", gap=0.2)  # backspace clears the draft
        _submit(cli, "/exit")
        exit_code = cli.wait_exit(timeout=10)
        assert exit_code == 0, f"/exit ended with {exit_code}"
        _assert_clean_exit_tail(cli.raw_output())
    finally:
        cli.close()
        endpoints.stop()


def test_inline_up_arrow_recalls_a_message_sent_in_an_earlier_chat(tmp_path: Path) -> None:
    """Input history outlives the chat: ↑ in a later chat recalls what was sent.

    The first process sends one message and exits. The next process in the
    same workspace starts with an empty draft; ↑ fills it with the earlier
    text, ↓ past the newest empties it again, and the recalled draft submits
    like a typed one.
    """
    endpoints = LocalEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _chat_env(config_dir, endpoints)

    cli = PtyCli(["agent", "chat"], env=env, cwd=workspace)
    try:
        cli.wait_for("/workspace")
        _submit(cli, "earlier chat message")
        _wait_plain(cli, "echo: earlier chat message (done)")
        _submit(cli, "/exit")
        exit_code = cli.wait_exit(timeout=10)
        assert exit_code == 0, f"/exit ended with {exit_code}"
    finally:
        cli.close()
    history = (config_dir / "input-history.jsonl").read_text(encoding="utf-8")
    assert [json.loads(line)["text"] for line in history.splitlines()] == ["earlier chat message"]

    cli = PtyCli(["agent", "chat"], env=env, cwd=workspace)
    try:
        _wait_plain_after(cli, _IDLE_FRAME_RE, 0)
        _press(cli, "\x1b[A")  # ↑: the newest message of this workspace
        cli.wait_for("❯ earlier chat message")
        settled = len(cli.raw_output())
        _press(cli, "\x1b[B")  # ↓ past the newest: the draft left before recalling
        cli.wait_for("❯ Message Snow", after=settled)
        settled = len(cli.raw_output())
        _press(cli, "\x1b[A")
        cli.wait_for("❯ earlier chat message", after=settled)
        cli.send("\r")
        _wait_plain(cli, "echo: earlier chat message (done)")
        _submit(cli, "/exit")
        exit_code = cli.wait_exit(timeout=10)
        assert exit_code == 0, f"/exit ended with {exit_code}"
        _assert_clean_exit_tail(cli.raw_output())
    finally:
        cli.close()
        endpoints.stop()


def test_inline_streamed_turn_order_tool_call_and_files_note(tmp_path: Path) -> None:
    """One real streamed turn in the raw stream, then the double-ctrl+c exit.

    After the banner the stream must show, in order: the user block, the
    one-line thinking summary, the tool row, the answer with its fenced code block and
    the created-files note and total time; an idle region frame without an activity row
    renders after the last answer line. The Write tool call really creates
    the file, and the double Ctrl+C path exits cleanly with the same byte
    tail as /exit.
    """
    endpoints = ScriptedTurnEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cli = PtyCli(["agent", "chat"], env=_chat_env(config_dir, endpoints), cwd=workspace)
    try:
        cli.wait_for("/workspace")
        banner_position = _plain(cli).find("snow-agent ")
        _submit(cli, _TURN_MESSAGE)
        _wait_chat_requests(endpoints, 2)
        plain = _wait_plain(cli, "Total time: ")
        previous = banner_position
        positions = []
        for marker in _TURN_ORDER_MARKERS:
            position = plain.find(marker, previous)
            assert position >= 0, f"{marker!r} missing from the stream after the banner"
            assert position > previous, f"{marker!r} printed out of order (before the prior line)"
            positions.append(position)
            previous = position
        # an idle region frame (no activity row) re-renders below the final answer
        idle_position = _wait_plain_after(cli, _IDLE_FRAME_RE, positions[-1])
        assert idle_position > positions[-1]

        assert (workspace / "answer.md").is_file()
        assert (workspace / "answer.md").read_text(encoding="utf-8") == (
            "created by the inline e2e turn"
        )

        # double Ctrl+C (idle, empty draft) exits with the same cleanup tail
        _press(cli, _CTRL_C)
        _wait_plain(cli, _EXIT_PROMPT)
        assert cli.proc.poll() is None
        _press(cli, _CTRL_C)
        exit_code = cli.wait_exit(timeout=10)
        assert exit_code == 0, f"double ctrl+c ended with {exit_code}"
        _assert_clean_exit_tail(cli.raw_output())
    finally:
        cli.close()
        endpoints.stop()


#: What a terminal sends for Shift+Tab (the mode switch of the chat).
_SHIFT_TAB = "\x1b[Z"
_PLAN_NOTE = "Plan mode · read-only research and questions; shift+tab returns to Auto"
_AUTO_NOTE = "Auto mode · the full tool set"
#: One ``AskUserQuestion`` call: a single question with two options.
_QUESTION_ARGS = {
    "questions": [
        {
            "header": "Storage",
            "question": "Which storage engine should the cache use?",
            "options": [
                {"label": "SQLite", "description": "Zero-config, file-based."},
                {"label": "Redis", "description": "Needs a server."},
            ],
        }
    ]
}
_QUESTION_LIST_HINT = "↑/↓ move · enter select · esc cancel"


class PlanQuestionEndpoints(LocalEndpoints):
    """Echo server whose first turn asks the user a question in Plan mode."""

    def chat_stream_chunks(self, body: dict) -> list[str]:
        turn = len(self.chat_requests)
        if turn == 1:
            call = {
                "index": 0,
                "id": "call-plan-e2e-1",
                "type": "function",
                "function": {"name": "AskUserQuestion", "arguments": json.dumps(_QUESTION_ARGS)},
            }
            return [
                _sse_delta({"tool_calls": [call]}),
                _sse_delta({}, finish_reason="tool_calls"),
                "data: [DONE]\n\n",
            ]
        if turn == 2:
            return [
                _sse_delta({"content": "Chose Redis.\n"}),
                _sse_delta({}, finish_reason="stop"),
                "data: [DONE]\n\n",
            ]
        return super().chat_stream_chunks(body)


def test_inline_plan_mode_question_card_and_back_to_auto(tmp_path: Path) -> None:
    """Shift+Tab over a real terminal: Plan mode, a question card, then Auto.

    Backtab switches an idle chat to Plan mode: its note reaches the
    scrollback and the status row carries the ``plan`` badge. The model's
    AskUserQuestion parks the turn on an inline card that replaces the live
    region (never a screen takeover); the user block above it has settled
    into the scrollback first, and no second model request leaves while the
    card waits. Down and enter pick Redis: the same turn goes on with the
    answer, and the question and its answer stay in the scrollback. Backtab
    again returns to Auto mode.
    """
    endpoints = PlanQuestionEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cli = PtyCli(["agent", "chat"], env=_chat_env(config_dir, endpoints), cwd=workspace)
    try:
        cli.wait_for("/workspace")
        settled = len(_plain(cli))
        _press(cli, _SHIFT_TAB)
        _wait_plain_after(cli, _PLAN_NOTE, settled)
        _wait_plain_after(cli, "· plan", settled)
        _assert_no_screen_takeover(cli.raw_output())

        settled = len(_plain(cli))
        _submit(cli, "which storage")
        _wait_chat_requests(endpoints, 1)
        _wait_plain_after(cli, "1/3 · options", settled)
        card = _wait_plain_after(cli, "❯ SQLite", settled)
        _wait_plain_after(cli, "╰", _plain(cli).find(_QUESTION_LIST_HINT, card))
        frame = _plain(cli)[settled:]
        # the user block went to the scrollback before the card covered the page
        assert 0 <= frame.find("❯ which storage") < frame.find("Which storage engine")
        assert "  Redis" in frame and "Other…" in frame
        assert "Zero-config, file-based." in frame
        assert len(endpoints.chat_requests) == 1, "the turn went on while the card waited"
        _assert_no_screen_takeover(cli.raw_output())

        _press(cli, "\x1b[B", gap=0.2)  # down: Redis
        _press(cli, "\r", gap=0.2)
        _wait_chat_requests(endpoints, 2)
        _wait_plain(cli, "Chose Redis.")
        later = _plain(cli)[card:]
        assert "Storage: Which storage engine should the cache use?\n" in later
        assert "→ Redis" in later and "✓ AskUserQuestion Storage · answered" in later
        _wait_plain_after(cli, _IDLE_FRAME_RE, card)

        settled = len(_plain(cli))
        _press(cli, _SHIFT_TAB)
        _wait_plain_after(cli, _AUTO_NOTE, settled)
        assert "· plan" not in _plain(cli)[_plain(cli).find(_AUTO_NOTE, settled) :]
        _assert_no_screen_takeover(cli.raw_output())

        _submit(cli, "/exit")
        exit_code = cli.wait_exit(timeout=10)
        assert exit_code == 0, f"/exit ended with {exit_code}"
        _assert_clean_exit_tail(cli.raw_output())
    finally:
        cli.close()
        endpoints.stop()


def test_inline_view_switches_screen_reset_and_model_popup(tmp_path: Path) -> None:
    """Silent view switches, the /clear screen reset and the inline model popup.

    ctrl+o and ctrl+t add nothing to the scrollback: only the status row's
    badge changes, in a re-rendered region frame. /clear scrolls the screen
    into the scrollback and prints the banner again as the first screen of
    the fresh session, without erasing anything; /model replaces the region
    rows with the full-viewport picker, and escape
    shrinks the region back to the base rows without any further picker
    frame.
    """
    endpoints = LocalEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cli = PtyCli(["agent", "chat"], env=_chat_env(config_dir, endpoints), cwd=workspace)
    try:
        cli.wait_for("/workspace")

        # ctrl+o: the badge shows up in the next region frame
        idle = len(_plain(cli))
        _press(cli, _CTRL_O)
        _wait_plain_after(cli, _TOOL_DETAIL_BADGE, idle)

        # ctrl+t adds its badge; a second ctrl+t drops it again
        _press(cli, _CTRL_T)
        _wait_plain_after(cli, _FINAL_ONLY_BADGE, idle)
        idle = len(_plain(cli))
        _press(cli, _CTRL_T)
        _wait_plain_after(cli, "/workspace", idle)  # the context row rendered again
        later = _plain(cli)[idle:]
        assert _FINAL_ONLY_BADGE not in later, "final-only stayed on after ctrl+t"
        assert _TOOL_DETAIL_BADGE in later, "ctrl+t must leave tool detail on"
        for note in ("tool detail on", "tool detail off", "final-only on", "final-only off"):
            assert note not in _plain(cli), f"{note!r} reached the scrollback"

        # /clear restarts the first screen: the rows above scroll into the
        # scrollback, then the banner and a re-rendered region follow
        settled = len(_plain(cli))
        _submit(cli, "/clear")
        vt = _ModeledInlineTerminal(100, 40, lambda _: None)
        _wait_vt(
            cli, vt, 0,
            lambda: _BANNER_TITLE in vt.viewport_lines()[1]
            and "❯ Message Snow" in vt.viewport_lines()[vt.cur_y]
            and vt.full_text().count(_BANNER_TITLE) == 2,
        )
        assert "model context reset" not in _plain(cli)[settled:]
        assert _WHOLE_SCREEN_SCROLL in cli.raw_output().replace(b"\r", b"")

        _assert_no_screen_takeover(cli.raw_output())

        # /model fills the live viewport in the normal terminal buffer.
        _submit(cli, "/model")
        picker_position = _wait_plain(cli, _MODEL_PICKER_TITLE).find(_MODEL_PICKER_TITLE)
        picker_hint_position = _plain(cli).find(_MODEL_PICKER_HINT, picker_position)
        assert picker_hint_position > picker_position, "the picker frame rendered incompletely"
        assert "[Favorites]" in _plain(cli)[picker_position:picker_hint_position]
        assert "1/1 · models" in _plain(cli)[picker_position:]
        assert "❯ e2e-chat-model" in _plain(cli)[picker_position:]
        assert "e2e/e2e-chat-model" not in _plain(cli)[picker_position:]
        _assert_no_screen_takeover(cli.raw_output())

        # escape closes the popup: the base region frame renders again and no
        # further picker frame follows
        _press(cli, _ESC)
        settled = _plain(cli).rfind(_MODEL_PICKER_TITLE)
        _wait_plain_after(cli, _IDLE_FRAME_RE, settled)
        time.sleep(1.0)
        count_after_escape = _plain(cli).count(_MODEL_PICKER_TITLE)
        time.sleep(1.0)
        assert _plain(cli).count(_MODEL_PICKER_TITLE) == count_after_escape, (
            "a picker frame rendered after escape: the popup did not close"
        )
        _assert_no_screen_takeover(cli.raw_output())
    finally:
        cli.close()
        endpoints.stop()


def test_inline_model_list_after_help_and_resize(tmp_path: Path) -> None:
    endpoints = LocalEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _chat_env(config_dir, endpoints)
    with (config_dir / "models.yaml").open("a", encoding="utf-8") as models:
        for number in range(2, 27):
            models.write(f"      - id: item-{number:02d}\n")
    cli = PtyCli(["agent", "chat"], env=env, cwd=workspace, foreground=True)
    assert cli._master is not None
    fd = cli._master
    vt = _ModeledInlineTerminal(100, 40, lambda payload: os.write(fd, payload))
    try:
        cli.wait_for("/workspace")
        # Mount help after the picker so its shared card styles load last.
        for command, title in (("/model", _MODEL_PICKER_TITLE), ("/help", "Help")):
            start = len(cli.raw_output())
            _submit(cli, command)
            cli.wait_for(title, after=start)
            cli.send_and_wait(_ESC, "Message Snow")

        _submit(cli, "/model")
        cursor = _wait_vt(cli, vt, 0, lambda: "[Favorites]" in vt.viewport_lines()[1])
        cli.send("\x1b[C")
        cursor = _wait_vt(cli, vt, cursor, lambda: "1/26 · models" in vt.viewport_lines()[0])
        rows = vt.viewport_lines()
        assert "❯ e2e-chat-model" in rows[5]
        assert [line.strip() for line in rows[6:31]] == [
            f"item-{number:02d}" for number in range(2, 27)
        ]

        cli.send("\x1b[A")
        cursor = _wait_vt(cli, vt, cursor, lambda: "❯ item-26" in vt.viewport_lines()[30])
        vt.resize(100, 16)
        _set_pty_winsz(fd, 100, 16)
        cursor = _wait_vt(cli, vt, cursor, lambda: "❯ item-26" in vt.viewport_lines()[-3])
        assert _MODEL_PICKER_HINT in vt.viewport_lines()[-1]
        vt.resize(100, 40)
        _set_pty_winsz(fd, 100, 40)
        _wait_vt(cli, vt, cursor, lambda: "❯ item-26" in vt.viewport_lines()[30])
        assert "e2e-chat-model" in vt.viewport_lines()[5]
    finally:
        cli.close()
        endpoints.stop()


def test_inline_model_switch_keeps_one_banner_and_updates_status(tmp_path: Path) -> None:
    """Repeated switches leave the conversation in place and update the model label."""
    endpoints = LocalEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _chat_env(config_dir, endpoints)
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
  - id: other
    protocol: openai
    base_url: {endpoints.base_url}
    api_key_file: k.env
    models:
      - id: second-model
        reasoning: true
        reasoning_options:
          - type: effort
            values: [low, high]
""",
        encoding="utf-8",
    )
    cli = PtyCli(["agent", "chat"], env=env, cwd=workspace)
    try:
        # Count the rendered banner across viewport and scrollback, including
        # repaints while typing, opening the picker and confirming a selection.
        vt = _ModeledInlineTerminal(100, 40, lambda _: None)

        def shows_model(label: str) -> bool:
            rows = [line for line in vt.viewport_lines() if line.strip()]
            return (
                len(rows) >= 10 and _BANNER_TITLE in rows[1]
                and rows[3].endswith(label) and f"{label} · auto" in rows[-1]
                and "❯ Message Snow" in vt.viewport_lines()[vt.cur_y]
            )

        cursor = _wait_vt(cli, vt, 0, lambda: shows_model("e2e-chat-model"))
        assert vt.full_text().count(_BANNER_TITLE) == 1

        _submit(cli, "/model")
        picker_position = _wait_plain(cli, _MODEL_PICKER_TITLE).find(_MODEL_PICKER_TITLE)
        picker_hint_position = _plain(cli).find(_MODEL_PICKER_HINT, picker_position)
        assert picker_hint_position > picker_position
        assert "[Favorites]" in _plain(cli)[picker_position:picker_hint_position]
        picker_text = _plain(cli)[picker_position:]
        assert "❯ e2e-chat-model" in picker_text
        assert "second-model" not in picker_text
        assert "e2e/e2e-chat-model" not in picker_text
        assert "other/second-model" not in picker_text

        cursor = _wait_vt(
            cli, vt, cursor,
            lambda: _MODEL_PICKER_TITLE in vt.viewport_lines()[0]
            and _MODEL_PICKER_HINT in vt.viewport_lines()[-1],
        )
        # Switch to the second provider, pin, then select from Favorites.
        settled = len(_plain(cli))
        _press(cli, "\x1b[C", "\x1b[C", gap=0.2)
        _wait_plain_after(cli, "[other]", settled)
        _wait_plain_after(cli, "❯ second-model", settled)
        _press(cli, "\x06", gap=0.2)
        settled = _wait_plain_after(cli, "ctrl+f / * unstar", settled)
        _press(cli, "*", gap=0.2)
        settled = _wait_plain_after(cli, "ctrl+f / * star", settled)
        _press(cli, "*", gap=0.2)
        settled = _wait_plain_after(cli, "ctrl+f / * unstar", settled)
        _press(cli, "\x1b[C", gap=0.2)
        settled = _wait_plain_after(cli, "[Favorites]", settled)
        _wait_plain_after(cli, "❯ second-model ★", settled)
        _press(cli, "\r", gap=0.4)
        _wait_plain_after(cli, "Thinking intensity", settled)
        settled = len(_plain(cli))
        _press(cli, "\r", gap=0.4)

        note_position = _wait_plain_after(
            cli, "Switched to other/second-model (thinking: low).", settled
        )
        _wait_plain_after(cli, "second-model · low", note_position)
        cursor = _wait_vt(cli, vt, cursor, lambda: shows_model("second-model · low"))
        assert vt.full_text().count(_BANNER_TITLE) == 1
        assert "e2e-chat-model" not in vt.full_text()

        settled = len(_plain(cli))
        _submit(cli, "/model e2e/e2e-chat-model")
        note = "Switched to e2e/e2e-chat-model."
        note_position = _wait_plain_after(cli, note, settled)
        _wait_plain_after(cli, "e2e-chat-model", note_position + len(note))
        _wait_vt(cli, vt, cursor, lambda: shows_model("e2e-chat-model"))
        assert vt.full_text().count(_BANNER_TITLE) == 1
        assert vt.full_text().count("Switched to other/second-model (thinking: low).") == 1
        assert vt.full_text().count(note) == 1
        assert _WHOLE_SCREEN_SCROLL not in cli.raw_output().replace(b"\r", b"")
        _assert_no_screen_takeover(cli.raw_output())
    finally:
        cli.close()
        endpoints.stop()

def test_pty_master_close_exits_inline_chat_when_idle(tmp_path: Path) -> None:
    """Closing the PTY master while idle ends the process cleanly (exit 0)."""
    endpoints = LocalEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cli = PtyCli(["agent", "chat"], env=_chat_env(config_dir, endpoints), cwd=workspace)
    try:
        cli.wait_for("/workspace")
        assert cli.proc.poll() is None
    finally:
        cli.close_master()
    exit_code = cli.wait_exit(timeout=10)
    assert exit_code == 0, (
        f"the inline chat did not exit cleanly after the master closed; exit={exit_code}"
    )
    cli.close()
    endpoints.stop()


def test_pty_master_close_exits_inline_chat_mid_turn(tmp_path: Path) -> None:
    """Closing the PTY master while a turn is running also ends the process."""
    endpoints = LocalEndpoints()
    endpoints.first_token_delay = 2.5
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cli = PtyCli(["agent", "chat"], env=_chat_env(config_dir, endpoints), cwd=workspace)
    try:
        cli.wait_for("/workspace")
        _submit(cli, "slow hello")
        _wait_chat_requests(endpoints, 1)
        cli.wait_for("running… · ctrl+c stop")
        assert cli.proc.poll() is None
    finally:
        cli.close_master()
    exit_code = cli.wait_exit(timeout=10)
    assert exit_code == 0, f"the inline chat did not exit cleanly mid-turn; exit={exit_code}"
    cli.close()
    endpoints.stop()


# ---- real terminal emulation: tmux scrollback contract --------------------------------


_TMUX_SERVER = f"snowe2e-{uuid4().hex}"

#: Dummy shell output printed before the chat starts; it must stay above
#: the banner and inside the terminal's own scrollback afterwards.
_DUMMY_CMDS = (
    "echo inline-e2e-dummy-one",
    "echo inline-e2e-dummy-two",
    "echo inline-e2e-dummy-3",
)
_DUMMY_NEEDLES = ("inline-e2e-dummy-one", "inline-e2e-dummy-two", "inline-e2e-dummy-3")
_PROMPT = "e2e-prompt$"
#: Enough turns in the 20-row pane to push the first two into scrollback.
_TURN_COUNT = 10


def _tmux(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["tmux", "-L", _TMUX_SERVER, *args],
        capture_output=True,
        text=True,
        timeout=30,
        check=check,
    )


def _tmux_capture(*, history: int = 0) -> str:
    args = ["capture-pane", "-t", "inline", "-p"]
    if history:
        args += ["-S", f"-{history}"]
    return _tmux(*args).stdout


def _tmux_wait_pane(
    needle: str, *, history: int = 0, timeout: float = 25.0,
    ready: Callable[[str], bool] | None = None,
) -> str:
    deadline = time.monotonic() + timeout
    pane = ""
    while time.monotonic() < deadline:
        pane = _tmux_capture(history=history)
        if needle in pane and (ready is None or ready(pane)):
            return pane
        time.sleep(0.05)
    raise AssertionError(
        f"{needle!r} not in the tmux pane within {timeout}s; pane:\n{pane[-2000:]}"
    )


def _tmux_wait_turn_done(reply: str, *, history: int = 0, timeout: float = 25.0) -> str:
    """Wait for ``reply`` and for the turn to close.

    The reply lands before the TUI finishes the turn (persisting, scrolling
    into the scrollback, redrawing); the activity row leaves only then.
    """
    return _tmux_wait_pane(
        reply, history=history, timeout=timeout,
        ready=lambda pane: "running… · ctrl+c stop" not in pane,
    )


def _tmux_type(text: str, *, pause: float = 0.35) -> None:
    _tmux("send-keys", "-t", "inline", "-l", text)
    time.sleep(pause)


def _tmux_key(key: str, *, pause: float = 0.35) -> None:
    _tmux("send-keys", "-t", "inline", key)
    time.sleep(pause)


def _tmux_submit(text: str) -> None:
    _tmux_type(text, pause=0)
    _tmux_wait_pane(f"❯ {text}")
    _tmux_key("Enter", pause=0)


def _visible_lines(pane: str) -> list[str]:
    return [line for line in pane.splitlines() if line.strip()]


def _save_chat_turn(
    store: SessionStore, workspace: Path, session_id: str, title: str, reply: str
) -> None:
    store.commit_turn(
        session_id=session_id, cwd=str(workspace), model_id="e2e/e2e-chat-model",
        thinking=None, user_text=title, reply=reply, files=[],
        delta_messages=[
            neutral_user_message(title),
            NeutralMessage("assistant", (TextPart(text=reply),)),
        ],
    )


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not on PATH")
def test_tmux_resume_leaves_only_the_selected_chat_visible(tmp_path: Path) -> None:
    endpoints = LocalEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _chat_env(config_dir, endpoints)
    store = SessionStore(base_dir=config_dir)
    second_id, third_id = "s-" + "b" * 16, "s-" + "c" * 16
    _save_chat_turn(store, workspace, second_id, "Saved B", "Reply from B")
    _save_chat_turn(store, workspace, third_id, "Saved C", "Reply from C")
    launch = shlex.join([
        "env", "-u", "http_proxy", "-u", "https_proxy", "-u", "all_proxy",
        f"SNOW_AGENT_CONFIG_DIR={config_dir}", "NO_PROXY=127.0.0.1,localhost",
        sys.executable, "-m", "snow_agent", "agent", "chat", "--cwd", str(workspace),
    ])
    _tmux("kill-server", check=False)
    try:
        _tmux("new-session", "-d", "-x", "110", "-y", "36", "-s", "inline", launch)
        _tmux_wait_pane("❯ Message Snow")
        _tmux_submit("Live turn in A")
        reply_a = "echo: Live turn in A (done)"
        _tmux_wait_pane(reply_a)
        _tmux_submit("/resume")
        _tmux_wait_pane("Resume session")
        _tmux_type("Saved B", pause=0)
        _tmux_wait_pane("1/1 · page 1/1")
        _tmux("resize-window", "-t", "inline", "-x", "101", "-y", "33")
        _tmux_key("Enter", pause=0)
        visible = _tmux_wait_pane("Reply from B")
        assert _visible_lines(visible)[0].startswith(f"── resumed {second_id}")
        assert "❯ Message Snow" in visible and reply_a not in visible
        assert _tmux_capture(history=500).count(reply_a) == 1

        _tmux_submit(f"/resume {third_id}")
        visible = _tmux_wait_pane("Reply from C")
        assert _visible_lines(visible)[0].startswith(f"── resumed {third_id}")
        assert "❯ Message Snow" in visible and "Reply from B" not in visible
        full = _tmux_capture(history=500)
        assert full.count(reply_a) == full.count("Reply from B") == 1

        _tmux_submit("Follow-up in C")
        _tmux_wait_pane("echo: Follow-up in C (done)")
        messages = endpoints.chat_requests[-1]["messages"]
        assert [message["content"] for message in messages[-3:]] == [
            "Saved C", "Reply from C", "Follow-up in C",
        ]
        _tmux_submit("/exit")
    finally:
        _tmux("kill-server", check=False)
        endpoints.stop()


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not on PATH")
def test_tmux_resume_occupied_screen_to_short_target_without_resize(tmp_path: Path) -> None:
    endpoints = ScriptedTurnEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _chat_env(config_dir, endpoints)
    store = SessionStore(base_dir=config_dir)
    short_b, short_c = "s-" + "b" * 16, "s-" + "c" * 16
    _save_chat_turn(store, workspace, short_b, "Short target B", "Short reply B")
    _save_chat_turn(store, workspace, short_c, "Short target C", "Short reply C")
    launch = shlex.join([
        "env", "-u", "http_proxy", "-u", "https_proxy", "-u", "all_proxy",
        f"SNOW_AGENT_CONFIG_DIR={config_dir}", "NO_PROXY=127.0.0.1,localhost",
        sys.executable, "-m", "snow_agent", "agent", "chat", "--cwd", str(workspace),
    ])
    _tmux("kill-server", check=False)
    try:
        _tmux("new-session", "-d", "-x", "100", "-y", "26", "-s", "inline", launch)
        _tmux_wait_pane("❯ Message Snow")
        _tmux_submit(_TURN_MESSAGE)
        _tmux_wait_pane("  │ A  answer.md", history=200)
        for index in range(1, 4):
            msg = f"Extra turn {index} in A"
            _tmux_submit(msg)
            _tmux_wait_pane(f"echo: {msg} (done)", history=200)

        # Cancel picker and invalid ID both keep Session A visible on screen.
        _tmux_submit("/resume")
        _tmux_wait_pane("Resume session")
        _tmux_key("Escape", pause=0)
        _tmux_wait_pane("echo: Extra turn 3 in A (done)")
        _tmux_submit("/resume s-0000000000000000")
        _tmux_wait_pane("session_not_found")
        assert "echo: Extra turn 3 in A (done)" in _tmux_capture()

        # Confirm short_b from the picker without resizing: Session A leaves the viewport.
        _tmux_submit("/resume")
        _tmux_wait_pane("Resume session")
        _tmux_type("Short target B", pause=0)
        _tmux_wait_pane("1/1 · page 1/1")
        _tmux_key("Enter", pause=0)
        visible = _tmux_wait_pane(
            "Short reply B",
            ready=lambda pane: (
                f"── resumed {short_b}" in pane.splitlines()[0]
                and "❯ Message Snow" in pane
            ),
        )
        assert visible.splitlines()[0].startswith(f"── resumed {short_b}")
        assert visible.index("❯ Short target B") < visible.index("Short reply B")
        for old_needle in (
            _TURN_MESSAGE,
            "✓ Write answer.md · created +1",
            "Here is the summary.",
            "Extra turn 3 in A",
            "echo: Extra turn 3 in A (done)",
        ):
            assert old_needle not in visible, f"{old_needle!r} leaked into visible:\n{visible}"
        full = _tmux_capture(history=1000)
        for preserved in (
            f"❯ {_TURN_MESSAGE}",
            "✓ Write answer.md · created +1",
            "Here is the summary.",
            "echo: Extra turn 3 in A (done)",
        ):
            assert full.count(preserved) == 1, f"{preserved!r} count != 1 in scrollback"

        # Direct /resume ID to another short session also clears short_b from the viewport.
        _tmux_submit(f"/resume {short_c}")
        visible = _tmux_wait_pane(
            "Short reply C",
            ready=lambda pane: (
                f"── resumed {short_c}" in pane.splitlines()[0]
                and "❯ Message Snow" in pane
            ),
        )
        assert visible.splitlines()[0].startswith(f"── resumed {short_c}")
        assert "Short reply B" not in visible and "echo: Extra turn 3 in A (done)" not in visible
        assert _tmux_capture(history=1000).count("Short reply B") == 1

        _tmux_submit("Follow-up in C")
        _tmux_wait_pane("echo: Follow-up in C (done)")
        messages = endpoints.chat_requests[-1]["messages"]
        assert [message["content"] for message in messages[-3:]] == [
            "Short target C", "Short reply C", "Follow-up in C",
        ]

        # /new contract stays intact after /resume.
        _tmux_submit("/new")
        _tmux_wait_pane(
            "previous session ",
            ready=lambda pane: len(_visible_lines(pane)) >= 2 and "snow-agent " in _visible_lines(pane)[1],
        )
        assert "Short reply C" not in _tmux_capture()
        assert _tmux_capture(history=1000).count("Short reply C") == 1
        _tmux_submit("/exit")
    finally:
        _tmux("kill-server", check=False)
        endpoints.stop()


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not on PATH")
def test_tmux_scrollback_shares_terminal_history(tmp_path: Path) -> None:
    """The core requirement, inside a real terminal emulator.

    Shell lines printed before the chat stay above the banner; after enough
    turns to fill the page, the oldest ones are recoverable only from the
    terminal's own scrollback; the live region keeps the last rows while the
    app runs; and after /exit the shell prompt follows the last transcript
    line with the region erased. The server socket is private and killed in
    the finally block.
    """
    endpoints = LocalEndpoints()
    _tmux("kill-server", check=False)
    try:
        _tmux(
            "new-session",
            "-d",
            "-x",
            "110",
            "-y",
            "20",
            "-s",
            "inline",
            f"exec env PS1='{_PROMPT}' /bin/sh -i",
        )
        config_dir = tmp_path / "config"
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        _chat_env(config_dir, endpoints)  # writes models.yaml + key file only
        launch = (
            "env -u http_proxy -u https_proxy -u all_proxy"
            f" SNOW_AGENT_CONFIG_DIR={config_dir} NO_PROXY=127.0.0.1,localhost"
            f" {sys.executable} -m snow_agent agent chat"
        )
        setup = "; ".join(_DUMMY_CMDS)
        _tmux_type(f"{setup}; cd {workspace} && {launch}", pause=0)
        _tmux_key("Enter", pause=0)
        _tmux_wait_pane("❯ Message Snow")

        # the dummy shell lines are still above the banner in the pane buffer
        full = _tmux_capture(history=500)
        banner_position = full.find("snow-agent ")
        assert banner_position >= 0, f"banner missing from the pane:\n{full}"
        for needle in _DUMMY_NEEDLES:
            position = full.find(needle)
            assert 0 <= position < banner_position, (
                f"{needle!r} must stay above the banner in the terminal buffer"
            )

        # several turns; each reply is echoed and lands in the pane buffer
        for index in range(1, _TURN_COUNT + 1):
            message = f"snow turn {index} please"
            _tmux_submit(message)
            _tmux_wait_turn_done(f"echo: {message} (done)", history=500, timeout=20)

        # the first turn left the full page but stays in the scrollback
        visible = _tmux_capture()
        full = _tmux_capture(history=2000)
        assert "snow turn 1 please" not in visible, "the first turn is stuck on the page"
        assert "snow turn 2 please" not in visible, "the second turn is stuck on the page"
        assert f"snow turn {_TURN_COUNT} please" in visible, "the newest turn left the page"
        assert "snow turn 1 please" in full
        assert "echo: snow turn 1 please (done)" in full
        for needle in _DUMMY_NEEDLES:
            assert needle in full, f"{needle!r} fell out of the terminal buffer entirely"

        # the live region occupies the last rows: input and context row; the
        # idle turn left no activity row
        lines = _visible_lines(visible)
        assert "e2e-chat-model" in lines[-1] and "/workspace" in lines[-1], lines[-5:]
        assert lines[-2].startswith("─") and lines[-4].startswith("─"), lines[-5:]
        assert "❯ Message Snow" in lines[-3], lines[-5:]

        # /new answers the row query: only the rows above the live region
        # scroll into the scrollback - each transcript row once, no live row
        # and no blank padding - and the banner reopens on the cleared screen.
        _tmux_submit("/new")
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            visible = _tmux_capture()
            vlines = _visible_lines(visible)
            if len(vlines) >= 2 and "snow-agent " in vlines[1]:
                break
            time.sleep(0.2)
        lines = _visible_lines(visible)
        assert any(ch in lines[0] for ch in ("▀", "▄", "█")), f"snowflake missing at top:\n{visible}"
        assert "snow-agent " in lines[1], f"the banner is not at the top:\n{visible}"
        # 6-row Glacier Crystal banner with model & workspace on rows 3..4,
        # no command or help entry, so the kept-session note follows directly.
        assert lines[3].endswith("e2e-chat-model"), lines[:6]
        assert lines[4].endswith("/workspace"), lines[:6]
        assert lines[6].startswith("previous session "), lines[:7]
        assert not any("snow turn" in line for line in lines), "old turns stayed on screen"
        assert lines[-2].startswith("─") and "e2e-chat-model" in lines[-1]

        full = _tmux_capture(history=4000)
        rows = full.splitlines()
        for needle in (
            f"echo: snow turn {number} please (done)" for number in range(1, _TURN_COUNT + 1)
        ):
            assert full.count(needle) == 1, f"{needle!r} is on the terminal twice"
        assert full.count("❯ Message Snow") == 1, "the input row reached the scrollback"
        assert sum("/workspace" in row and "e2e-chat-model" in row for row in rows) == 1, (
            "the context row reached the scrollback"
        )
        # Each 6-row banner places "snow-agent " on row 1 (top tip is row 0).
        banners = [i - 1 for i, row in enumerate(rows) if "snow-agent " in row]
        assert len(banners) == 2
        # Every reply ends with one timing note. The next banner immediately follows.
        reply_rows = [i for i, row in enumerate(rows) if "(done)" in row]
        totals = [i for i, row in enumerate(rows) if row.startswith("Total time: ")]
        assert len(totals) == _TURN_COUNT
        assert totals == [i + 2 for i in reply_rows]
        assert totals[-1] + 1 == banners[1], rows[reply_rows[-1] : banners[1] + 2]

        # /exit returns to the shell; the prompt follows the last transcript line
        _tmux_submit("/exit")
        _tmux_wait_pane(_PROMPT, timeout=15)
        visible = _tmux_capture()
        full = _tmux_capture(history=2000)
        assert "❯ Message Snow" not in visible, "the live region survived the exit"
        last_reply_position = full.rfind(f"echo: snow turn {_TURN_COUNT} please (done)")
        prompt_position = full.rfind(_PROMPT)
        assert 0 < last_reply_position < prompt_position, (
            "the shell prompt must follow the last transcript line after exit"
        )
    finally:
        subprocess.run(
            ["tmux", "-L", _TMUX_SERVER, "kill-server"], capture_output=True, timeout=30
        )
        endpoints.stop()


def _long_turn_lines(turn: int) -> list[str]:
    #: zero-padded, so no line is a prefix of another one
    return [f"long turn {turn} line {number:02d}" for number in range(60)]


class _LongTurnEndpoints(LocalEndpoints):
    """Every turn answers with more lines than the terminal is tall.

    The first answer arrives as one chunk, the second one row at a time
    with a pause after every chunk: the two pacings a trim has to survive.
    The second answer's rows come without a blank line, so each one evicts a
    two-row block of the first: the region shrinks, the terminal scrolls its
    last transcript row away, and the region ends up pinned to the first row.
    """

    def __init__(self) -> None:
        super().__init__()
        self.chunk_pause = 0.01

    def chat_stream_chunks(self, body: dict) -> list[str]:
        turn = len(self.chat_requests)
        lines = _long_turn_lines(turn)
        if turn == 1:
            lines = ["\n\n".join(lines) + "\n"]
        else:
            lines = [line + "\n" for line in lines]
        return (
            [_sse_delta({"content": text}) for text in lines]
            + [_sse_delta({}, finish_reason="stop"), "data: [DONE]\n\n"]
        )


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not on PATH")
def test_tmux_turn_taller_than_the_terminal_lands_once_and_the_chat_goes_on(tmp_path: Path) -> None:
    """One turn taller than the terminal, inside a real terminal emulator.

    The blocks that outgrow the page move into the terminal's scrollback
    once each and in order, also once the region covers every row of the
    terminal (a print from its first row must not clear the screen: tmux
    keeps a cleared screen in the scrollback, live rows and all); the turn
    ends, the live region keeps the last rows and the next turn still runs.
    The trim used to reprint its oldest block forever here: the page froze
    and the terminal flooded.
    """
    endpoints = _LongTurnEndpoints()
    _tmux("kill-server", check=False)
    try:
        _tmux(
            "new-session",
            "-d",
            "-x",
            "110",
            "-y",
            "28",
            "-s",
            "inline",
            f"exec env PS1='{_PROMPT}' /bin/sh -i",
        )
        config_dir = tmp_path / "config"
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        _chat_env(config_dir, endpoints)  # writes models.yaml + key file only
        launch = (
            "env -u http_proxy -u https_proxy -u all_proxy"
            f" SNOW_AGENT_CONFIG_DIR={config_dir} NO_PROXY=127.0.0.1,localhost"
            f" {sys.executable} -m snow_agent agent chat"
        )
        _tmux_type(f"cd {workspace} && {launch}", pause=0.5)
        _tmux_key("Enter", pause=1.0)
        _tmux_wait_pane("❯ Message Snow")

        for turn in (1, 2):
            _tmux_submit("a long answer please")
            last = f"long turn {turn} line 59"
            full = _tmux_wait_pane(
                last, history=2000, timeout=20,
                ready=lambda pane: _visible_lines(pane)[-2].startswith("─"),
            )

            # the oldest lines are in the scrollback, the newest on the page:
            # every line of the answer is on the terminal exactly once, in order
            lines = _long_turn_lines(turn)
            positions = []
            for line in lines:
                count = full.count(line)
                assert count == 1, f"{line!r} is on the terminal {count} times"
                positions.append(full.find(line))
            assert positions == sorted(positions), "the answer lines are out of order"
            assert full.find("❯ a long answer please") < positions[0]

            # the turn ended (no activity row: the composer's border sits right
            # above the context row) and the live region still owns the last rows
            visible = _visible_lines(_tmux_capture())
            assert visible[-2].startswith("─"), f"turn {turn} never ended"
            assert "e2e-chat-model" in visible[-1], visible[-5:]

        _tmux_type("/exit")
        _tmux_key("Enter")
        _tmux_wait_pane(_PROMPT, timeout=15)
    finally:
        subprocess.run(
            ["tmux", "-L", _TMUX_SERVER, "kill-server"], capture_output=True, timeout=30
        )
        endpoints.stop()


def test_inline_ctrl_o_opens_the_rows_a_turn_left_on_the_page(tmp_path: Path) -> None:
    """ctrl+o opens the thinking row and the tool row the finished turn left on the page.

    Until then the thinking row is the one-line summary and the tool row its
    single line, both shown before the press. The region then renders them
    opened: the thinking header with the whole text, one source line per row,
    and the tool row with its detail. The next press folds both again.
    """
    endpoints = ScriptedTurnEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cli = PtyCli(["agent", "chat"], env=_chat_env(config_dir, endpoints), cwd=workspace)
    try:
        cli.wait_for("/workspace")
        _submit(cli, _TURN_MESSAGE)
        files_at = _wait_plain(cli, "  │ A  answer.md").find("  │ A  answer.md")
        _wait_plain_after(cli, _IDLE_FRAME_RE, files_at)  # the turn ended
        assert "▾ thinking" not in _plain(cli)  # never rendered opened

        settled = len(_plain(cli))
        mark = len(cli.raw_output())
        _press(cli, _CTRL_O)
        deadline = time.monotonic() + 15.0
        while True:
            assert time.monotonic() < deadline, "the opened rows never rendered"
            later = _plain(cli)[settled:]
            if _OPENED_ROW_RE.search(later) and _OPENED_TOOL_RE.search(later):
                break
            time.sleep(0.1)
        assert _TOOL_DETAIL_BADGE in later
        assert cli.raw_output()[mark:].count(_SESSION_REDRAW) == 1

        settled = len(_plain(cli))
        mark = len(cli.raw_output())
        _press(cli, _CTRL_O)
        _wait_plain_after(cli, "/workspace", settled)  # the context row rendered again
        later = _plain(cli)[settled:]
        assert "▾ thinking" not in later and "│ 1 + created by the inline e2e turn" not in later
        assert _TOOL_DETAIL_BADGE not in later
        assert cli.raw_output()[mark:].count(_SESSION_REDRAW) == 1
        _assert_no_screen_takeover(cli.raw_output().replace(_SESSION_REDRAW, b""))
    finally:
        cli.close()
        endpoints.stop()


class _BashTurnEndpoints(LocalEndpoints):
    """The second real Bash call waits for the test to release it."""

    def chat_stream_chunks(self, body: dict) -> list[str]:
        step = len(self.chat_requests)
        if step > 2:
            return [
                _sse_delta({"reasoning_content": "review the results"}),
                _sse_delta({"content": "Both checks finished."}),
                _sse_delta({}, finish_reason="stop"),
                "data: [DONE]\n\n",
            ]
        thought = "start second check" if step == 2 else "".join(
            f"first trace {i:02}\n" for i in range(25)
        )
        command = "printf FIRST" if step == 1 else (
            "while [ ! -f go ]; do sleep 0.1; done; printf SECOND"
        )
        call = {
            "index": 0, "id": f"bash{step}", "type": "function",
            "function": {"name": "Bash", "arguments": json.dumps({"command": command})},
        }
        return [
            _sse_delta({"reasoning_content": thought}),
            _sse_delta({"tool_calls": [call]}),
            _sse_delta({}, finish_reason="tool_calls"),
            "data: [DONE]\n\n",
        ]


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not on PATH")
def test_tmux_ctrl_o_keeps_running_bash_in_order_across_overflow(tmp_path: Path) -> None:
    endpoints = _BashTurnEndpoints()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = tmp_path / "config"
    _chat_env(config, endpoints)
    launch = shlex.join([
        "env", "-u", "http_proxy", "-u", "https_proxy", "-u", "all_proxy",
        f"SNOW_AGENT_CONFIG_DIR={config}", "NO_PROXY=127.0.0.1,localhost",
        sys.executable, "-m", "snow_agent", "agent", "chat", "--cwd", str(workspace),
    ])

    def check_order(pane: str, *extra: str) -> None:
        markers = (
            "❯ test order", "first trace 00", "first trace 24", "✓ Bash printf FIRST",
            "│  FIRST", "start second check", "Bash while", *extra,
        )
        assert all(pane.count(marker) == 1 for marker in markers), pane
        positions = [pane.index(marker) for marker in markers]
        assert positions == sorted(positions), pane

    try:
        _tmux("new-session", "-d", "-x", "100", "-y", "17", "-s", "inline", launch)
        _tmux_wait_pane("Message Snow")
        _tmux_submit("test order")
        _tmux_wait_pane("Bash while")
        for press in range(3):
            _tmux_key("C-o", pause=0)
            if press == 1:
                compact = _tmux_wait_pane(
                    "Bash while", history=500, ready=lambda text: "tool-detail" not in text
                )
                assert "first trace" not in compact and "stdout:" not in compact
            else:
                check_order(
                    _tmux_wait_pane("╰─ running…", history=500),
                    "╰─ running…", "running… · ctrl+c stop",
                )
        (workspace / "go").touch()
        pane = _tmux_wait_turn_done("Both checks finished.", history=500)
        check_order(pane, "│  SECOND", "review the results", "Both checks finished.")
        assert "running…" not in pane and "Running ·" not in pane
        _tmux_key("C-o", pause=0)
        compact = _tmux_wait_pane("Finished · 2 steps", history=500)
        assert "first trace" not in compact and "stdout:" not in compact
        assert compact.count("Both checks finished.") == 1
        assert compact.index("✓ Bash printf FIRST") < compact.index("✓ Bash while [")
        assert "review the results" in compact
        _tmux_submit("/exit")
    finally:
        (workspace / "go").touch()
        _tmux("kill-server", check=False)
        endpoints.stop()


class _LongAnswerTurnEndpoints(ScriptedTurnEndpoints):
    """Turn 1 runs thinking + Write, then emits a long final answer past the viewport."""

    def chat_stream_chunks(self, body: dict) -> list[str]:
        if len(self.chat_requests) == 2:
            body_text = "\n\n".join(
                f"Long final answer paragraph {i} pushing activity off page."
                for i in range(32)
            )
            return [
                _sse_delta({"content": body_text + "\n"}),
                _sse_delta({}, finish_reason="stop"),
                "data: [DONE]\n\n",
            ]
        return super().chat_stream_chunks(body)


def _assert_no_alt_screen_or_mouse(raw: bytes) -> None:
    """Even on full-session ctrl+o inline redraws, alternate screen and mouse stay off."""
    for forbidden in (
        b"\x1b[?1049h",
        b"\x1b[?1049l",
        b"\x1b[?1000h",
        b"\x1b[?1006h",
        b"\x1b[?1002h",
        b"\x1b[?1003h",
        b"\x1b[?1015h",
        b"\x1b[>25u",
    ):
        assert forbidden not in raw, f"raw stream contains {forbidden!r}"
    assert raw.count(b"\x1b[>1u") == 1


def test_inline_ctrl_o_expands_after_long_answer_and_in_resumed_session(tmp_path: Path) -> None:
    """ctrl+o redraws the full session expanded/collapsed in native scrollback
    both after a long final answer and after --continue (Antigravity CLI style)."""
    endpoints = _LongAnswerTurnEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _chat_env(config_dir, endpoints)

    cli = PtyCli(["agent", "chat"], env=env, cwd=workspace)
    try:
        cli.wait_for("/workspace")
        _submit(cli, _TURN_MESSAGE)
        files_at = _wait_plain(cli, "  │ A  answer.md").find("  │ A  answer.md")
        _wait_plain_after(cli, _IDLE_FRAME_RE, files_at)

        # ActivityGroup was evicted by the long final answer; ctrl+o redraws full session expanded.
        settled = len(_plain(cli))
        raw_mark = len(cli.raw_output())
        _press(cli, _CTRL_O)
        _wait_plain_after(cli, _OPENED_ROW_RE, settled)
        _wait_plain_after(cli, _OPENED_TOOL_RE, settled)
        _wait_plain_after(cli, _TOOL_DETAIL_BADGE, settled)
        assert _SESSION_REDRAW in cli.raw_output()[raw_mark:]
        _assert_no_alt_screen_or_mouse(cli.raw_output())

        # Pressing ctrl+o again redraws the whole session collapsed back cleanly.
        settled = len(_plain(cli))
        raw_mark = len(cli.raw_output())
        _press(cli, _CTRL_O)
        _wait_plain_after(cli, "Finished · 1 step", settled)
        _wait_plain_after(cli, _IDLE_FRAME_RE, settled)
        later = _plain(cli)[settled:]
        assert "▾ thinking" not in later and "1 + created by the inline e2e turn" not in later
        assert _TOOL_DETAIL_BADGE not in later
        assert _SESSION_REDRAW in cli.raw_output()[raw_mark:]
        _assert_no_alt_screen_or_mouse(cli.raw_output())

        _submit(cli, "/exit")
        assert cli.wait_exit(timeout=10) == 0
        tail = cli.raw_output()[-500:]
        for seq in _EXIT_TAIL_SEQUENCES:
            assert seq in tail
    finally:
        cli.close()

    # Reopen the saved session via --continue; ctrl+o expands & collapses persisted details inline.
    resumed = PtyCli(["agent", "chat", "--continue"], env=env, cwd=workspace)
    try:
        _wait_plain(resumed, "  │ A  answer.md")
        _wait_plain_after(resumed, _IDLE_FRAME_RE, _plain(resumed).find("  │ A  answer.md"))

        settled = len(_plain(resumed))
        raw_mark = len(resumed.raw_output())
        _press(resumed, _CTRL_O)
        _wait_plain_after(resumed, _OPENED_ROW_RE, settled)
        _wait_plain_after(resumed, _OPENED_TOOL_RE, settled)
        _wait_plain_after(resumed, _TOOL_DETAIL_BADGE, settled)
        assert _SESSION_REDRAW in resumed.raw_output()[raw_mark:]
        _assert_no_alt_screen_or_mouse(resumed.raw_output())

        settled = len(_plain(resumed))
        raw_mark = len(resumed.raw_output())
        _press(resumed, _CTRL_O)
        _wait_plain_after(resumed, "Finished · 1 step", settled)
        _wait_plain_after(resumed, _IDLE_FRAME_RE, settled)
        later = _plain(resumed)[settled:]
        assert "▾ thinking" not in later and "1 + created by the inline e2e turn" not in later
        assert _TOOL_DETAIL_BADGE not in later
        assert _SESSION_REDRAW in resumed.raw_output()[raw_mark:]
        _assert_no_alt_screen_or_mouse(resumed.raw_output())

        _submit(resumed, "/exit")
        assert resumed.wait_exit(timeout=10) == 0
        tail = resumed.raw_output()[-500:]
        for seq in _EXIT_TAIL_SEQUENCES:
            assert seq in tail
    finally:
        resumed.close()
        endpoints.stop()


@dataclass
class _VtRow:
    cells: list[str]
    soft_wrapped: bool = False

    def text(self) -> str:
        return "".join(ch for ch in self.cells if ch != "").rstrip()


class _ModeledInlineTerminal:
    """Minimal VT/ANSI viewport+scrollback emulator that models real terminal
    reflow + cursor repositioning on TIOCSWINSZ resize and answers CSI 6n DSR.

    Bare PTY fds do not reflow buffer text or translate cursor coordinates across
    window resizes on their own; this models an xterm.js/tmux-like grid so PTY
    tests exercise real post-reflow DSR + CSI 2K clearing and verify cursor
    and live-region invariants.

    ``synchronized`` also answers the mode 2026 query with "set" and models
    synchronized output: ``updates`` holds the cursor column and the row under
    it as the terminal shows them at the end of each update. While an update
    is in progress the terminal keeps the snapshot from its begin marker, the
    cursor included, so a composition drawn at the cursor stays where that
    snapshot put it.
    """

    def __init__(
        self,
        cols: int,
        rows: int,
        responder: Callable[[bytes], None],
        *,
        synchronized: bool = False,
    ) -> None:
        self.cols = cols
        self.rows = rows
        self._respond = responder
        self.synchronized = synchronized
        self.updates: list[tuple[int, str]] = []
        self.scrollback: list[_VtRow] = []
        self.screen: list[_VtRow] = [_VtRow([]) for _ in range(rows)]
        self.cur_x = 0
        self.cur_y = 0
        self._buf = b""
        self.saw_csi_2j = False
        self.saw_csi_3j = False
        self.saw_cup = False

    def _newline(self) -> None:
        if self.cur_y + 1 >= self.rows:
            self.scrollback.append(self.screen.pop(0))
            self.screen.append(_VtRow([]))
        else:
            self.cur_y += 1

    def _put_char(self, ch: str) -> None:
        cw = max(1, cell_len(ch))
        if self.cur_x + cw > self.cols:
            self.screen[self.cur_y].soft_wrapped = True
            self.cur_x = 0
            self._newline()
        row = self.screen[self.cur_y]
        if len(row.cells) < self.cur_x + cw:
            row.cells.extend([" "] * (self.cur_x + cw - len(row.cells)))
        row.cells[self.cur_x] = ch
        if cw == 2:
            row.cells[self.cur_x + 1] = ""
        self.cur_x += cw

    def _handle_csi(self, params: str, final: str) -> None:
        if self.synchronized and params.startswith("?2026"):
            if final == "p":
                self._respond(b"\x1b[?2026;1$y")  # mode report: set, i.e. supported
            elif final == "l":
                self.updates.append((self.cur_x, self.screen[self.cur_y].text()))
            return
        clean = params.lstrip("?>=<")
        parts = [int(p) if p.isdigit() else 0 for p in clean.split(";")] if clean else []
        n1 = parts[0] if parts else 0
        if final == "n" and params == "6":
            self._respond(f"\x1b[{self.cur_y + 1};{self.cur_x + 1}R".encode("ascii"))
        elif final == "A":
            self.cur_y = max(0, self.cur_y - max(1, n1))
        elif final == "B":
            self.cur_y = min(self.rows - 1, self.cur_y + max(1, n1))
        elif final == "C":
            self.cur_x = min(self.cols - 1, self.cur_x + max(1, n1))
        elif final == "D":
            self.cur_x = max(0, self.cur_x - max(1, n1))
        elif final == "G":
            self.cur_x = max(0, min(self.cols - 1, max(1, n1) - 1))
        elif final in ("H", "f"):
            self.saw_cup = True
            row = max(1, n1) if len(parts) >= 1 and parts[0] else 1
            col = max(1, parts[1]) if len(parts) >= 2 and parts[1] else 1
            self.cur_y = max(0, min(self.rows - 1, row - 1))
            self.cur_x = max(0, min(self.cols - 1, col - 1))
        elif final == "K":
            row = self.screen[self.cur_y]
            if n1 == 0:
                row.cells = row.cells[: self.cur_x]
                row.soft_wrapped = False
            elif n1 == 1:
                for idx in range(min(self.cur_x + 1, len(row.cells))):
                    row.cells[idx] = " "
            elif n1 == 2:
                row.cells = []
                row.soft_wrapped = False
        elif final == "J":
            if n1 == 0:
                self.screen[self.cur_y].cells = self.screen[self.cur_y].cells[: self.cur_x]
                self.screen[self.cur_y].soft_wrapped = False
                for idx in range(self.cur_y + 1, self.rows):
                    self.screen[idx] = _VtRow([])
            elif n1 == 2:
                self.saw_csi_2j = True
                for idx in range(self.rows):
                    self.screen[idx] = _VtRow([])
            elif n1 == 3:
                self.saw_csi_3j = True
                self.scrollback.clear()

    def feed(self, data: bytes) -> None:
        buf = self._buf + data
        self._buf = b""
        idx = 0
        while idx < len(buf):
            b = buf[idx]
            if b == 0x1B:
                if idx + 1 >= len(buf):
                    self._buf = buf[idx:]
                    return
                nxt = buf[idx + 1]
                if nxt == ord("["):
                    end = idx + 2
                    while end < len(buf) and not (0x40 <= buf[end] <= 0x7E):
                        end += 1
                    if end >= len(buf):
                        self._buf = buf[idx:]
                        return
                    params = buf[idx + 2 : end].decode("ascii", errors="ignore")
                    final = chr(buf[end])
                    self._handle_csi(params, final)
                    idx = end + 1
                    continue
                if nxt == ord("]"):
                    end = idx + 2
                    while end < len(buf):
                        if buf[end] == 0x07:
                            end += 1
                            break
                        if buf[end] == 0x1B and end + 1 < len(buf) and buf[end + 1] == ord("\\"):
                            end += 2
                            break
                        end += 1
                    else:
                        self._buf = buf[idx:]
                        return
                    idx = end
                    continue
                idx += 2
                continue
            if b == 0x0D:
                self.cur_x = 0
                idx += 1
                continue
            if b == 0x0A:
                self._newline()
                idx += 1
                continue
            if b == 0x08:
                self.cur_x = max(0, self.cur_x - 1)
                idx += 1
                continue
            if b < 0x20 or b == 0x7F:
                idx += 1
                continue
            # UTF-8 character decoding with partial-sequence buffering
            need = 1
            if b >= 0xF0:
                need = 4
            elif b >= 0xE0:
                need = 3
            elif b >= 0xC0:
                need = 2
            if idx + need > len(buf):
                self._buf = buf[idx:]
                return
            ch = buf[idx : idx + need].decode("utf-8", errors="replace")
            idx += need
            self._put_char(ch)

    def resize(self, new_cols: int, new_rows: int) -> None:
        all_rows = self.scrollback + self.screen
        cur_abs = len(self.scrollback) + self.cur_y
        last_used = cur_abs
        for r_idx in range(len(all_rows) - 1, -1, -1):
            if any(c not in (" ", "") for c in all_rows[r_idx].cells):
                last_used = max(last_used, r_idx)
                break

        new_all: list[_VtRow] = []
        new_cur_abs = 0
        new_cur_x = 0

        para_cells: list[str] = []
        para_has_cursor = False
        para_cursor_idx = 0

        def flush_para() -> None:
            nonlocal new_cur_abs, new_cur_x, para_cells, para_has_cursor, para_cursor_idx
            # Trim trailing padding spaces on hard newline unless cursor sits beyond them.
            end = len(para_cells)
            min_keep = para_cursor_idx if para_has_cursor else 0
            while end > min_keep and para_cells[end - 1] == " ":
                end -= 1
            cells = para_cells[:end]
            if not cells:
                row_idx = len(new_all)
                new_all.append(_VtRow([], soft_wrapped=False))
                if para_has_cursor:
                    new_cur_abs = row_idx
                    new_cur_x = min(para_cursor_idx, new_cols - 1)
            else:
                pos = 0
                cur_row_cells: list[str] = []
                cur_row_start = 0
                while pos < len(cells):
                    ch = cells[pos]
                    if ch == "":
                        pos += 1
                        continue
                    cw = max(1, cell_len(ch))
                    if len(cur_row_cells) + cw > new_cols and cur_row_cells:
                        row_idx = len(new_all)
                        new_all.append(_VtRow(cur_row_cells, soft_wrapped=True))
                        if para_has_cursor and cur_row_start <= para_cursor_idx < pos:
                            new_cur_abs = row_idx
                            new_cur_x = min(para_cursor_idx - cur_row_start, new_cols - 1)
                        cur_row_start = pos
                        cur_row_cells = []
                    if cur_row_start == pos and len(cur_row_cells) == 0:
                        pass
                    if para_has_cursor and pos == para_cursor_idx:
                        new_cur_abs = len(new_all)
                        new_cur_x = len(cur_row_cells)
                    cur_row_cells.append(ch)
                    if cw == 2:
                        cur_row_cells.append("")
                    pos += cw if (pos + 1 < len(cells) and cells[pos + 1] == "" and cw == 2) else 1
                last_row_idx = len(new_all)
                new_all.append(_VtRow(cur_row_cells, soft_wrapped=False))
                if para_has_cursor and para_cursor_idx >= pos:
                    new_cur_abs = last_row_idx
                    new_cur_x = min(len(cur_row_cells) + (para_cursor_idx - pos), new_cols - 1)
            para_cells = []
            para_has_cursor = False
            para_cursor_idx = 0

        for idx, row in enumerate(all_rows[: last_used + 1]):
            if idx == cur_abs:
                para_has_cursor = True
                para_cursor_idx = len(para_cells) + self.cur_x
            para_cells.extend(row.cells)
            if not row.soft_wrapped:
                flush_para()
        if para_cells:
            flush_para()

        viewport_start = max(0, len(new_all) - new_rows)
        if new_cur_abs < viewport_start:
            viewport_start = new_cur_abs
        self.scrollback = new_all[:viewport_start]
        self.screen = new_all[viewport_start : viewport_start + new_rows]
        while len(self.screen) < new_rows:
            self.screen.append(_VtRow([]))
        self.cols = new_cols
        self.rows = new_rows
        self.cur_y = max(0, min(new_rows - 1, new_cur_abs - viewport_start))
        self.cur_x = max(0, min(new_cols - 1, new_cur_x))

    def viewport_lines(self) -> list[str]:
        return [row.text() for row in self.screen]

    def full_text(self) -> str:
        return "\n".join(row.text() for row in self.scrollback + self.screen)


def _set_pty_winsz(master_fd: int, cols: int, rows: int) -> None:
    fcntl.ioctl(
        master_fd,
        termios.TIOCSWINSZ,
        struct.pack("HHHH", rows, cols, 0, 0),
    )


def _pump_vt(
    cli: PtyCli,
    vt: _ModeledInlineTerminal,
    cursor: int,
    *,
    duration: float = 0.0,
) -> int:
    deadline = time.monotonic() + duration
    while True:
        raw = cli.raw_output()
        if len(raw) > cursor:
            vt.feed(raw[cursor:])
            cursor = len(raw)
        if time.monotonic() >= deadline:
            return cursor
        time.sleep(0.02)


def _wait_vt(
    cli: PtyCli,
    vt: _ModeledInlineTerminal,
    cursor: int,
    predicate: Callable[[], bool],
    *,
    timeout: float = 20.0,
) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        cursor = _pump_vt(cli, vt, cursor, duration=0.02)
        if predicate():
            return cursor
    raise AssertionError(
        "modeled terminal condition not met;\n"
        f"cursor=({vt.cur_x},{vt.cur_y}) cols={vt.cols} rows={vt.rows}\n"
        + "\n".join(f"{i:02d}: {line!r}" for i, line in enumerate(vt.viewport_lines()))
    )


def test_inline_resume_uses_viewport_and_pages_with_terminal_arrows(tmp_path: Path) -> None:
    endpoints = LocalEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _chat_env(config_dir, endpoints)
    store = SessionStore(base_dir=config_dir)
    for number in range(1, 18):
        sid = f"s-{number:016x}"
        title = f"Saved conversation {number:02d}"
        reply = "Original chat reply" if number == 17 else "Earlier reply"
        _save_chat_turn(store, workspace, sid, title, reply)
    cli = PtyCli(
        ["agent", "chat", "--session", sid], env=env, cwd=workspace, foreground=True,
    )
    assert cli._master is not None
    fd = cli._master
    vt = _ModeledInlineTerminal(120, 16, lambda payload: os.write(fd, payload))
    try:
        _set_pty_winsz(fd, 120, 16)
        cursor = _wait_vt(
            cli, vt, 0, lambda: "Original chat reply" in vt.full_text()
            and _live_rule(120) in vt.viewport_lines(),
        )
        _submit(cli, "/resume")
        cursor = _wait_vt(cli, vt, cursor, lambda: "1/17 · page 1/2" in vt.viewport_lines()[0])
        viewport = vt.viewport_lines()
        assert viewport[0].startswith(" Resume session")
        assert "←/→ page" in viewport[-1]
        assert "Saved conversation 06" in viewport[-2]
        assert all("s-0000" not in line and "Message Snow" not in line for line in viewport)

        _press(cli, "\x1b[C")
        cursor = _wait_vt(cli, vt, cursor, lambda: "13/17 · page 2/2" in vt.viewport_lines()[0])
        assert "❯   Saved conversation 05" in vt.viewport_lines()[3]
        _press(cli, "\x1b[A")
        cursor = _wait_vt(cli, vt, cursor, lambda: "12/17 · page 1/2" in vt.viewport_lines()[0])
        assert "❯   Saved conversation 06" in vt.viewport_lines()[-2]
        _press(cli, "\x1b[B")
        cursor = _wait_vt(cli, vt, cursor, lambda: "13/17 · page 2/2" in vt.viewport_lines()[0])
        _press(cli, "\x1b[D")
        cursor = _wait_vt(cli, vt, cursor, lambda: "1/17 · page 1/2" in vt.viewport_lines()[0])

        vt.resize(95, 13)
        _set_pty_winsz(fd, 95, 13)
        cursor = _wait_vt(
            cli, vt, cursor, lambda: "Saved conversation 09" in vt.viewport_lines()[-2]
        )
        assert "←/→ page" in vt.viewport_lines()[-1]
        _press(cli, _ESC)
        cursor = _wait_vt(
            cli, vt, cursor, lambda: any("Message Snow" in line for line in vt.viewport_lines())
            and all("Resume session" not in line for line in vt.viewport_lines()),
        )
        assert vt.full_text().count("Original chat reply") == 1

        _submit(cli, "/resume")
        cursor = _wait_vt(cli, vt, cursor, lambda: "1/17 · page 1/2" in vt.viewport_lines()[0])
        _press(cli, "\x1b[C")
        cursor = _wait_vt(cli, vt, cursor, lambda: "10/17 · page 2/2" in vt.viewport_lines()[0])
        _press(cli, "\r")
        cursor = _wait_vt(
            cli, vt, cursor,
            lambda: "Earlier reply" in vt.viewport_lines()
            and "❯ Message Snow" in vt.viewport_lines()[vt.cur_y],
        )
        resumed_viewport = vt.viewport_lines()
        assert resumed_viewport[0].startswith("── resumed ")
        assert "Original chat reply" not in "\n".join(resumed_viewport)
        assert "❯ Saved conversation 08" in resumed_viewport
        assert vt.full_text().count("Original chat reply") == 1
        _submit(cli, "/exit")
        assert cli.wait_exit(timeout=10) == 0
        _assert_no_screen_takeover(cli.raw_output())
    finally:
        cli.close()
        endpoints.stop()


def test_inline_resume_scrolls_long_history_after_resize_without_cursor_reports(
    tmp_path: Path,
) -> None:
    endpoints = LocalEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _chat_env(config_dir, endpoints)
    store = SessionStore(base_dir=config_dir)
    old_id, target_id = "s-" + "a" * 16, "s-" + "b" * 16
    _save_chat_turn(store, workspace, old_id, "Previous session", "Previous reply")
    replies = [f"Long history reply {index:02d}." for index in range(1, 17)]
    for index, reply in enumerate(replies, 1):
        _save_chat_turn(store, workspace, target_id, f"Long history turn {index:02d}", reply)
    cli = PtyCli(["agent", "chat", "--session", old_id], env=env, cwd=workspace, foreground=True)
    try:
        assert cli._master is not None
        fd = cli._master
        _set_pty_winsz(fd, 110, 36)
        vt = _ModeledInlineTerminal(110, 36, lambda _payload: None)
        cursor = _wait_vt(
            cli, vt, 0,
            lambda: "Previous reply" in vt.viewport_lines()
            and "❯ Message Snow" in vt.viewport_lines()[vt.cur_y],
        )
        _submit(cli, "/resume")
        cursor = _wait_vt(
            cli, vt, cursor,
            lambda: any("❯   Long history turn 01" in line for line in vt.viewport_lines()),
        )
        vt.resize(95, 20)
        _set_pty_winsz(fd, 95, 20)
        _press(cli, "\r", gap=0)
        _wait_vt(
            cli, vt, cursor,
            lambda: replies[-1] in vt.viewport_lines()
            and "❯ Message Snow" in vt.viewport_lines()[vt.cur_y],
        )
        visible = vt.viewport_lines()
        assert "Previous reply" not in visible and replies[0] not in visible
        assert all("Resume session" not in line for line in visible)
        full = vt.full_text()
        assert full.count("Previous reply") == 1
        assert all(full.count(reply) == 1 for reply in replies)
        assert sorted(replies, key=full.index) == replies
        _submit(cli, "/exit")
        assert cli.wait_exit(timeout=10) == 0
        _assert_no_screen_takeover(cli.raw_output())
    finally:
        cli.close()
        endpoints.stop()


@pytest.mark.parametrize("answer_dsr", [True, False], ids=["dsr-reply", "dsr-fallback"])
def test_inline_resume_clears_occupied_screen_for_short_target(
    tmp_path: Path, answer_dsr: bool
) -> None:
    endpoints = ScriptedTurnEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _chat_env(config_dir, endpoints)
    store = SessionStore(base_dir=config_dir)
    short_b, short_c = "s-" + "b" * 16, "s-" + "c" * 16
    _save_chat_turn(store, workspace, short_b, "Short target B", "Short reply B")
    _save_chat_turn(store, workspace, short_c, "Short target C", "Short reply C")
    cli = PtyCli(["agent", "chat"], env=env, cwd=workspace, foreground=True)
    try:
        assert cli._master is not None
        fd = cli._master
        _set_pty_winsz(fd, 100, 26)
        responder = (lambda payload: os.write(fd, payload)) if answer_dsr else (lambda _payload: None)
        vt = _ModeledInlineTerminal(100, 26, responder)
        cursor = _wait_vt(
            cli, vt, 0, lambda: "❯ Message Snow" in vt.viewport_lines()[vt.cur_y],
        )
        _submit(cli, _TURN_MESSAGE)
        cursor = _wait_vt(
            cli, vt, cursor,
            lambda: "  │ A  answer.md" in vt.full_text()
            and "❯ Message Snow" in vt.viewport_lines()[vt.cur_y],
        )
        for index in range(1, 4):
            msg = f"Extra turn {index} in A"
            _submit(cli, msg)
            cursor = _wait_vt(
                cli, vt, cursor,
                lambda m=msg: f"echo: {m} (done)" in vt.full_text()
                and "❯ Message Snow" in vt.viewport_lines()[vt.cur_y],
            )

        # Esc from picker and invalid ID keep Session A visible.
        _submit(cli, "/resume")
        cursor = _wait_vt(cli, vt, cursor, lambda: "Resume session" in vt.viewport_lines()[0])
        _press(cli, _ESC)
        cursor = _wait_vt(
            cli, vt, cursor,
            lambda: "echo: Extra turn 3 in A (done)" in vt.viewport_lines()
            and "❯ Message Snow" in vt.viewport_lines()[vt.cur_y],
        )
        _submit(cli, "/resume s-0000000000000000")
        cursor = _wait_vt(
            cli, vt, cursor,
            lambda: any("session_not_found" in line for line in vt.viewport_lines())
            and "❯ Message Snow" in vt.viewport_lines()[vt.cur_y],
        )
        assert "echo: Extra turn 3 in A (done)" in vt.viewport_lines()

        # Picker confirmation without resize moves Session A out of viewport.
        _submit(cli, "/resume")
        cursor = _wait_vt(cli, vt, cursor, lambda: "Resume session" in vt.viewport_lines()[0])
        cli.send("Short target B")
        cursor = _wait_vt(cli, vt, cursor, lambda: "1/1 · page 1/1" in vt.viewport_lines()[0])
        _press(cli, "\r", gap=0)
        cursor = _wait_vt(
            cli, vt, cursor,
            lambda: "Short reply B" in vt.viewport_lines()
            and "❯ Message Snow" in vt.viewport_lines()[vt.cur_y],
        )
        visible = vt.viewport_lines()
        assert visible[0].startswith(f"── resumed {short_b}")
        assert visible.index("❯ Short target B") < visible.index("Short reply B")
        visible_text = "\n".join(visible)
        for old_needle in (
            _TURN_MESSAGE,
            "✓ Write answer.md · created +1",
            "Here is the summary.",
            "Extra turn 3 in A",
            "echo: Extra turn 3 in A (done)",
            "Resume session",
        ):
            assert old_needle not in visible_text, f"{old_needle!r} stayed in viewport"
        full = vt.full_text()
        for preserved in (
            f"❯ {_TURN_MESSAGE}",
            "✓ Write answer.md · created +1",
            "Here is the summary.",
            "echo: Extra turn 3 in A (done)",
        ):
            assert full.count(preserved) == 1

        # Direct /resume ID (also exercises _deaf immediate fallback when answer_dsr is False).
        _submit(cli, f"/resume {short_c}")
        cursor = _wait_vt(
            cli, vt, cursor,
            lambda: "Short reply C" in vt.viewport_lines()
            and "❯ Message Snow" in vt.viewport_lines()[vt.cur_y],
        )
        visible = vt.viewport_lines()
        assert visible[0].startswith(f"── resumed {short_c}")
        assert "Short reply B" not in visible and "echo: Extra turn 3 in A (done)" not in visible
        assert vt.full_text().count("Short reply B") == 1

        _submit(cli, "Follow-up after resume")
        cursor = _wait_vt(
            cli, vt, cursor,
            lambda: "echo: Follow-up after resume (done)" in vt.viewport_lines()
            and "❯ Message Snow" in vt.viewport_lines()[vt.cur_y],
        )
        messages = endpoints.chat_requests[-1]["messages"]
        assert [message["content"] for message in messages[-3:]] == [
            "Short target C", "Short reply C", "Follow-up after resume",
        ]

        _submit(cli, "/exit")
        assert cli.wait_exit(timeout=10) == 0
        _assert_no_screen_takeover(cli.raw_output())
    finally:
        cli.close()
        endpoints.stop()


@pytest.mark.parametrize("category", ["Web Search", "LLM"])
def test_inline_masked_key_caret_tracks_paste_arrows_and_resize(
    tmp_path: Path, category: str
) -> None:
    endpoints = LocalEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _chat_env(config_dir, endpoints)
    env["SNOW_AGENT_CATALOG_URL"] = endpoints.catalog_url
    cli = PtyCli(["agent", "chat"], env=env, cwd=workspace, foreground=True)
    assert cli._master is not None
    master = cli._master
    vt = _ModeledInlineTerminal(100, 40, lambda data: os.write(master, data))
    key = "masked-caret-" + "a" * 55
    try:
        _submit(cli, "/connect")
        cli.wait_for("[LLM]")
        if category == "LLM":
            # The curated provider page is immediate; no catalog wait.
            cli.wait_for("Select a model provider")
            cli.wait_for("Custom endpoint")  # rows rendered
            time.sleep(0.4)  # settle: the filter input takes focus after refresh
            cli.send_and_wait("zhip", "zhip")
            cli.send_and_wait("\r", "Step 1/2")
            cli.send_and_wait("\r", "Step 2/2")
        else:
            cli.send_and_wait("\x1b[C", "[Web Search]")
            cli.send_and_wait("\r", "enter save")
        cli.wait_for_raw(_key_caret("A"))

        before = len(cli.raw_output())
        cli.send(f"\x1b[200~{key}\x1b[201~")
        cli.wait_for_raw(_key_caret(" ", prefix="•" * len(key)), after=before)
        before = len(cli.raw_output())
        cli.send("\x1b[D")
        cli.wait_for_raw(_key_caret("•", prefix="•" * (len(key) - 1)), after=before)

        def caret_on_last_bullet() -> bool:
            row = vt.viewport_lines()[vt.cur_y]
            return "•" in row and row.rfind("•") == vt.cur_x

        cursor = _wait_vt(cli, vt, 0, caret_on_last_bullet)
        vt.resize(48, 22)
        _set_pty_winsz(master, 48, 22)
        pattern = _key_caret("•", prefix="•")
        _wait_vt(
            cli,
            vt,
            cursor,
            lambda: bool(pattern.search(cli.raw_output(), cursor)) and caret_on_last_bullet(),
        )
        assert key.encode() not in cli.raw_output()
    finally:
        cli.close()
        endpoints.stop()


def test_inline_pty_resize_reflows_and_keeps_single_live_region(tmp_path: Path) -> None:
    """Real PTY + TIOCSWINSZ resize with modeled reflow and DSR cursor reports.

    Models real terminal reflow + cursor translation on resize and answers
    CSI 6n DSR queries over the PTY master. Pre-fix code emitted CSI 2J / stale
    wide frames that wrapped and failed to climb back over the wrapped footer,
    leaving duplicate/old-size live regions and a misplaced cursor.

    Scope note: the modeled VT grid verifies POSIX PTY SIGWINCH delivery, DSR
    cursor round-trip, reflow erase boundaries, and single live-region redraw;
    actual IDE canvas/mouse-drag rendering in Antigravity IDE xterm.js cannot
    be driven directly in headless POSIX PTY tests and is verified manually.
    """
    endpoints = _LongTurnEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cli = PtyCli(
        ["agent", "chat"],
        env=_chat_env(config_dir, endpoints),
        cwd=workspace,
        foreground=True,
    )
    vt: _ModeledInlineTerminal | None = None
    assert cli._master is not None
    master_fd = cli._master

    def respond(payload: bytes) -> None:
        if cli._master is not None:
            try:
                os.write(cli._master, payload)
            except OSError:
                pass

    def nonempty_viewport() -> list[str]:
        return [ln for ln in vt.viewport_lines() if ln.strip()]

    try:
        cols, rows = 90, 20
        _set_pty_winsz(master_fd, cols, rows)
        vt = _ModeledInlineTerminal(cols, rows, respond)
        cursor = 0

        # Wait until initial live region at 90 cols is painted.
        cursor = _wait_vt(
            cli,
            vt,
            cursor,
            lambda: any(_live_rule(90) == ln for ln in vt.viewport_lines())
            and any("/workspace" in ln for ln in vt.viewport_lines()),
        )

        # Fill more than one screen so TurnTail + scrollback are populated.
        _submit(cli, "fill screen")
        _wait_chat_requests(endpoints, 1)
        cursor = _wait_vt(
            cli,
            vt,
            cursor,
            lambda: "long turn 1 line 59" in vt.full_text()
            and len(nonempty_viewport()) >= 4
            and nonempty_viewport()[-2] == _live_rule(90)
            and "/workspace" in nonempty_viewport()[-1],
        )

        # Narrow + shorten via TIOCSWINSZ (90x20 -> 48x14) and model reflow simultaneously.
        vt.resize(48, 14)
        _set_pty_winsz(master_fd, 48, 14)
        cursor = _pump_vt(cli, vt, cursor, duration=0.35)
        cursor = _wait_vt(
            cli,
            vt,
            cursor,
            lambda: sum(1 for ln in vt.viewport_lines() if _live_rule(48) in ln) == 2
            and len(nonempty_viewport()) >= 4
            and nonempty_viewport()[-2] == _live_rule(48)
            and nonempty_viewport()[-4] == _live_rule(48)
            and "❯ Message Snow" in nonempty_viewport()[-3]
            and "e2e-chat-model" in nonempty_viewport()[-1],
        )

        vp = vt.viewport_lines()
        assert all("─" * 49 not in ln for ln in vp), f"stale wide border remains: {vp}"
        assert sum(1 for ln in vp if "❯ Message Snow" in ln) == 1, vp
        assert "❯ Message Snow" in vp[vt.cur_y], f"cursor not on input row: cur=({vt.cur_x},{vt.cur_y}) vp={vp}"

        # Rapid drag burst (48x14 -> 62x16 -> 54x15) leaves clean 54-col live region.
        for next_c, next_r in ((62, 16), (54, 15)):
            vt.resize(next_c, next_r)
            _set_pty_winsz(master_fd, next_c, next_r)
            cursor = _pump_vt(cli, vt, cursor, duration=0.01)
        cursor = _pump_vt(cli, vt, cursor, duration=0.3)
        cursor = _wait_vt(
            cli,
            vt,
            cursor,
            lambda: len(nonempty_viewport()) >= 4
            and nonempty_viewport()[-2] == _live_rule(54)
            and nonempty_viewport()[-4] == _live_rule(54)
            and "❯ Message Snow" in nonempty_viewport()[-3],
        )
        assert "❯ Message Snow" in vt.viewport_lines()[vt.cur_y]

        # Typing echoes onto the active input row, and Enter submits once above live region.
        _press(cli, "hello after resize", gap=0.2)
        cursor = _wait_vt(
            cli,
            vt,
            cursor,
            lambda: "hello after resize" in vt.viewport_lines()[vt.cur_y],
        )
        _press(cli, "\r", gap=0.2)
        _wait_chat_requests(endpoints, 2)
        cursor = _wait_vt(
            cli,
            vt,
            cursor,
            lambda: "long turn 2 line 59" in vt.full_text()
            and len(nonempty_viewport()) >= 4
            and nonempty_viewport()[-2] == _live_rule(54)
            and "❯ Message Snow" in nonempty_viewport()[-3],
        )
        full = vt.full_text()
        assert full.count("❯ hello after resize") == 1
        assert full.count("long turn 2 line 59") == 1
        assert full.find("❯ hello after resize") < full.find("long turn 2 line 00")

        # Never took over screen or cleared viewport/scrollback with CSI 2J / CSI 3J / CSI H.
        _assert_no_screen_takeover(cli.raw_output())
        assert not vt.saw_csi_2j
        assert not vt.saw_csi_3j
        assert not vt.saw_cup

        _submit(cli, "/exit")
        exit_code = cli.wait_exit(timeout=15.0)
        assert exit_code == 0
        _pump_vt(cli, vt, cursor, duration=0.1)
        _assert_clean_exit_tail(cli.raw_output())
    finally:
        cli.close()
        endpoints.stop()


#: Answer rows of the streaming turn: more than the page of the 40-row
#: terminal keeps, so rows keep leaving it for the scrollback while it runs.
_STREAM_ROWS = tuple(f"streamed answer row {number:02d}" for number in range(90))


class _StreamingTurnEndpoints(LocalEndpoints):
    """One turn that waits for its first token, thinks, calls a tool, then streams.

    The first response streams thinking and the Write call; the second streams
    ``_STREAM_ROWS`` one row per chunk with a pause after each, so the page
    keeps giving its oldest rows to the scrollback while the turn runs.
    """

    def __init__(self) -> None:
        super().__init__()
        self.first_token_delay = 0.3
        self.chunk_pause = 0.01

    def chat_stream_chunks(self, body: dict) -> list[str]:
        turn = len(self.chat_requests)
        if turn == 1:
            call = {
                "index": 0,
                "id": "call-sync-e2e-1",
                "type": "function",
                "function": {
                    "name": "Write",
                    "arguments": json.dumps(
                        {"path": "sync.md", "content": "written by the synchronized e2e turn"}
                    ),
                },
            }
            return [
                _sse_delta({"reasoning_content": "thinking line one.\n"}),
                _sse_delta({"reasoning_content": "thinking line two.\n"}),
                _sse_delta({"tool_calls": [call]}),
                _sse_delta({}, finish_reason="tool_calls"),
                "data: [DONE]\n\n",
            ]
        if turn == 2:
            return [_sse_delta({"content": row + "\n"}) for row in _STREAM_ROWS] + [
                _sse_delta({}, finish_reason="stop"),
                "data: [DONE]\n\n",
            ]
        return super().chat_stream_chunks(body)


def test_inline_running_turn_is_whole_updates_with_the_cursor_kept_on_the_input_row(
    tmp_path: Path,
) -> None:
    """A running turn on a terminal that reports synchronized output.

    Every frame of a running turn carries the terminal cursor through the
    region's top-left, and the lines leaving the page used to be a write of
    their own that ended with the cursor left right there. A terminal draws
    the IME composition at its cursor, so composing while a turn ran made the
    composition flicker up to that corner. With the mode reported, the turn
    must reach the terminal as complete updates only - the lines that leave
    the page and the repaint that follows them in one update, a spinner tick
    one update, nothing outside an update - and every update must end with
    the cursor back on the input row. Keystroke echo is an update too.
    """
    endpoints = _StreamingTurnEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cli = PtyCli(["agent", "chat"], env=_chat_env(config_dir, endpoints), cwd=workspace)
    assert cli._master is not None

    def respond(payload: bytes) -> None:
        if cli._master is not None:
            try:
                os.write(cli._master, payload)
            except OSError:
                pass

    vt = _ModeledInlineTerminal(100, 40, respond, synchronized=True)
    try:
        cursor = _wait_vt(
            cli, vt, 0, lambda: any(_live_rule(100) in ln for ln in vt.viewport_lines())
        )

        message = "stream a long answer"
        cli.wait_for("❯")
        cli.send_and_wait(message, f"❯ {message}")
        settled = _settled_length(cli)
        cursor = _pump_vt(cli, vt, cursor, duration=0.0)
        typed = cli.raw_output()[:settled]
        assert typed.endswith(_SYNC_END), (
            "the draft echo was not sent as a synchronized update although the "
            f"terminal reported mode 2026; tail:\n{typed[-300:]!r}"
        )

        first_update = len(vt.updates)
        start = len(cli.raw_output())
        cli.send("\r")
        position = _wait_plain_after(cli, _STREAM_ROWS[-1], start)
        _wait_plain_after(cli, _IDLE_FRAME_RE, position)  # the turn ended
        end = _settled_length(cli)
        cursor = _pump_vt(cli, vt, cursor, duration=0.0)

        turn = cli.raw_output()[start:end]
        outside = _SYNC_BLOCK_RE.sub(b"", turn)
        assert not outside, (
            "the running turn wrote outside a synchronized update; a terminal "
            "shows every intermediate cursor position of such bytes:\n"
            f"{outside[:600]!r}"
        )
        blocks = _SYNC_BLOCK_RE.findall(turn)
        texts = [_stripped(block) for block in blocks]
        # every update carries the whole live region and ends on the input row
        assert all("❯ Message Snow" in text for text in texts)
        updates = vt.updates[first_update:]
        assert len(updates) == len(blocks)
        assert all("❯ Message Snow" in row for _column, row in updates), (
            "an update of the running turn ended with the cursor off the input row:\n"
            f"{[row for _column, row in updates if '❯ Message Snow' not in row][:3]}"
        )
        # A row is drawn by the frames of every update until it leaves the page,
        # which is the last update that shows it. That update is also the one
        # that prints it: the lines and the repaint that follows are one update.
        last_shown = {
            row: max(index for index, text in enumerate(texts) if row in text)
            for row in _STREAM_ROWS
        }
        printed = [row for row, index in last_shown.items() if index < len(blocks) - 1]
        assert len(printed) >= len(_STREAM_ROWS) // 2, (
            f"only {len(printed)} answer rows left the page while the turn ran"
        )
        assert len(blocks) > len(printed), "no update of the turn was a plain repaint"
        for row in printed:
            text = texts[last_shown[row]]
            assert text.find(row) < text.find("❯ Message Snow"), (
                f"{row!r} left the page in an update without the repaint that follows it"
            )
        assert (workspace / "sync.md").is_file()

        _submit(cli, "/exit")
        exit_code = cli.wait_exit(timeout=10)
        assert exit_code == 0, f"/exit ended with {exit_code}"
        _assert_synchronized_updates(cli.raw_output())
        _assert_clean_exit_tail(cli.raw_output(), synchronized=True)
    finally:
        cli.close()
        endpoints.stop()


def _assert_turn_once(buffer: str, *, where: str) -> None:
    """Each line of the scripted turn is stored once. Nothing already shown is lost."""
    expected = {
        "❯ " + _TURN_MESSAGE: 1,
        "Finished · 1 step": 1,
        "thinking line two.": 1,
        "✓ Write answer.md · created +1": 1,
        "Here is the summary.": 1,
        "Key points": 1,
        "  │ A  answer.md": 1,
        "❯ Message Snow": 1,
    }
    for needle, count in expected.items():
        assert buffer.count(needle) == count, (
            f"{where}: {needle!r} appears {buffer.count(needle)} times, want {count}\n{buffer}"
        )
    assert "thinking line one." not in buffer, f"{where}: an earlier line reached the terminal"
    assert "▄ █ ▄" in buffer, f"{where}: the banner was erased\n{buffer}"
    assert _PROMPT in buffer, f"{where}: the shell line was erased\n{buffer}"


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not on PATH")
def test_tmux_resize_keeps_each_transcript_line_once(tmp_path: Path) -> None:
    """One scripted turn, then width/height/drag resizes, inside real tmux.

    Narrowing must not copy the turn into scrollback (padding used to wrap
    every row). Shortening scrolls the top of the page into scrollback; those
    rows are not drawn again. A later widen or drag must not erase lines that
    have already left the page and exist only on screen or in scrollback.
    """
    endpoints = ScriptedTurnEndpoints()
    _tmux("kill-server", check=False)
    try:
        _tmux(
            "new-session",
            "-d",
            "-x",
            "100",
            "-y",
            "32",
            "-s",
            "inline",
            f"exec env PS1='{_PROMPT}' /bin/sh -i",
        )
        config_dir = tmp_path / "config"
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        _chat_env(config_dir, endpoints)
        launch = (
            "env -u http_proxy -u https_proxy -u all_proxy"
            f" SNOW_AGENT_CONFIG_DIR={config_dir} NO_PROXY=127.0.0.1,localhost"
            f" {sys.executable} -m snow_agent agent chat"
        )
        _tmux_type(f"cd {workspace} && {launch}", pause=0.4)
        _tmux_key("Enter", pause=1.0)
        _tmux_wait_pane("❯ Message Snow", timeout=20)
        _tmux_submit(_TURN_MESSAGE)
        _wait_chat_requests(endpoints, 2, timeout=30)
        _tmux_wait_pane("Here is the summary.", history=200, timeout=25)
        _tmux_wait_pane("  │ A  answer.md", history=200, timeout=20)
        time.sleep(0.5)

        def settle(where: str) -> None:
            time.sleep(0.6)
            _assert_turn_once(_tmux_capture(history=4000), where=where)

        _tmux("resize-window", "-t", "inline", "-x", "70", "-y", "32")
        settle("narrow 70x32")
        _tmux("resize-window", "-t", "inline", "-x", "70", "-y", "16")
        settle("short 70x16")
        _tmux("resize-window", "-t", "inline", "-x", "100", "-y", "16")
        settle("wide 100x16")
        for width, height in ((80, 20), (60, 24), (90, 18), (70, 28)):
            _tmux("resize-window", "-t", "inline", "-x", str(width), "-y", str(height))
            time.sleep(0.04)
        settle("drag burst")
        # The banner and the shell line that preceded the chat are still there.
        full = _tmux_capture(history=4000)
        assert "snow-agent" in full
        assert _PROMPT in full
    finally:
        subprocess.run(
            ["tmux", "-L", _TMUX_SERVER, "kill-server"], capture_output=True, timeout=30
        )
        endpoints.stop()


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not on PATH")
def test_tmux_resize_all_directions_menus_modals_and_exit(tmp_path: Path) -> None:
    """Real tmux pane resize matrix: narrow/wide/tall/short/drag bursts,
    mid-turn streaming + queued draft, slash menu, /model modal, /new, and /exit."""

    def wait_for_composer(width: int, marker: str) -> list[str]:
        # tmux can reflow the previous frame before the app receives SIGWINCH.
        # Check the same capture that shows the new width and an idle composer.
        def ready(pane: str) -> bool:
            lines = _visible_lines(pane)
            return len(lines) >= 4 and lines[-2] == _live_rule(width)

        return _visible_lines(_tmux_wait_pane(marker, ready=ready))

    def picker_width(pane: str) -> int:
        return next(
            (cell_len(line) for line in pane.splitlines() if _MODEL_PICKER_TITLE in line), 0
        )

    endpoints = ScriptedTurnEndpoints()
    endpoints.chunk_pause = 0.08
    _tmux("kill-server", check=False)
    try:
        _tmux(
            "new-session",
            "-d",
            "-x",
            "100",
            "-y",
            "24",
            "-s",
            "inline",
            f"exec env PS1='{_PROMPT}' /bin/sh -i",
        )
        config_dir = tmp_path / "config"
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        _chat_env(config_dir, endpoints)
        launch = (
            "env -u http_proxy -u https_proxy -u all_proxy"
            f" SNOW_AGENT_CONFIG_DIR={config_dir} NO_PROXY=127.0.0.1,localhost"
            f" {sys.executable} -m snow_agent agent chat"
        )
        _tmux_type(f"cd {workspace} && {launch}", pause=0.5)
        _tmux_key("Enter", pause=1.0)
        _tmux_wait_pane("❯ Message Snow")

        # 1) Complete one turn, resize narrower+shorter, then wider+taller.
        _tmux_submit("turn one before resize")
        _wait_chat_requests(endpoints, 1)
        _tmux_wait_pane("  │ A  answer.md")

        for w, h in ((52, 16), (108, 28), (64, 20), (54, 15), (70, 22)):
            _tmux("resize-window", "-t", "inline", "-x", str(w), "-y", str(h))
            time.sleep(0.05)
        vis = wait_for_composer(70, "❯ Message Snow")
        assert vis[-4] == _live_rule(70), vis[-5:]
        assert sum(1 for ln in vis if "❯ Message Snow" in ln) == 1, vis

        # 2) Mid-turn streaming + queued draft while resizing narrower.
        _tmux_type("mid stream turn", pause=0.2)
        _tmux_key("Enter", pause=0)
        _tmux_wait_pane("echo: mid stream turn")
        _tmux_type("queued follow-up", pause=0)
        _tmux_key("C-n", pause=0)
        _tmux("resize-window", "-t", "inline", "-x", "56", "-y", "18")
        _wait_chat_requests(endpoints, 3, timeout=30.0)
        vis = wait_for_composer(56, "queued follow-up")
        assert sum(1 for ln in vis if "❯ Message Snow" in ln) == 1, vis

        # 3) Keep the slash menu open while narrowing, then clear the draft.
        _tmux_type("/mo", pause=0.2)
        _tmux_wait_pane("/model")
        _tmux("resize-window", "-t", "inline", "-x", "48", "-y", "16")
        vis = wait_for_composer(48, "/model")
        assert "❯ /mo" in "\n".join(vis)
        _tmux_key("BSpace", pause=0.1)
        _tmux_key("BSpace", pause=0.1)
        _tmux_key("BSpace", pause=0.1)

        # 4) Widen the model picker twice, then dismiss it.
        _tmux_type("/model", pause=0.2)
        _tmux_key("Enter", pause=0.5)
        picker = _tmux_wait_pane(_MODEL_PICKER_TITLE)
        for w, h in ((52, 18), (86, 24)):
            previous = picker_width(picker)
            _tmux("resize-window", "-t", "inline", "-x", str(w), "-y", str(h))
            picker = _tmux_wait_pane(
                _MODEL_PICKER_TITLE,
                ready=lambda pane, before=previous: picker_width(pane) > before,
            )
        assert "e2e-chat-model" in picker, picker
        _tmux_key("Escape", pause=0)
        wait_for_composer(86, "❯ Message Snow")

        # 5) Post-resize /new reprints banner at new width, /exit returns clean shell prompt.
        _tmux_type("/new", pause=0.2)
        _tmux_key("Enter", pause=0.5)
        vis = wait_for_composer(86, "kept on disk.")
        assert sum(1 for ln in vis if "❯ Message Snow" in ln) == 1, vis

        _tmux_type("/exit", pause=0.2)
        _tmux_key("Enter", pause=0.5)
        _tmux_wait_pane(_PROMPT, timeout=15)
        full = _tmux_capture(history=1000)
        assert "❯ turn one before resize" in full
        assert "❯ mid stream turn" in full
        assert full.count("❯ queued follow-up") == 1
        assert "Message Snow" not in full
        assert "kept on disk." in full
    finally:
        subprocess.run(
            ["tmux", "-L", _TMUX_SERVER, "kill-server"], capture_output=True, timeout=30
        )
        endpoints.stop()


def test_inline_project_switch_binds_write_and_history_to_target(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = tmp_path / "target-repo"
    subprocess.run(["git", "init", "-q", str(target)], check=True)
    endpoints = ScriptedTurnEndpoints()
    config = tmp_path / "config"
    env = {**_chat_env(config, endpoints), "HOME": str(tmp_path)}
    cli = PtyCli(["agent", "chat"], env=env, cwd=workspace)
    try:
        vt = _ModeledInlineTerminal(100, 40, lambda _: None)
        cursor = _wait_vt(
            cli, vt, 0,
            lambda: "~/workspace" in vt.viewport_lines()[4]
            and "❯ Message Snow" in vt.viewport_lines()[vt.cur_y],
        )
        _submit(cli, "/project")
        cli.wait_for("✓ Standalone workspace")
        cli.wait_for("ctrl+r refresh")
        cli.wait_for("~/target-repo")
        cli.send_and_wait("target-repo", "1/1 · workspaces")
        cli.send("\r")
        _wait_vt(
            cli, vt, cursor,
            lambda: _BANNER_TITLE in vt.viewport_lines()[1]
            and "~/target-repo" in vt.viewport_lines()[4]
            and "❯ Message Snow" in vt.viewport_lines()[vt.cur_y]
            and vt.full_text().count(_BANNER_TITLE) == 2,
        )
        _submit(cli, _TURN_MESSAGE)
        _wait_plain(cli, "  │ A  answer.md")
        _submit(cli, "/exit")
        assert cli.wait_exit() == 0
        _assert_clean_exit_tail(cli.raw_output())
        assert (target / "answer.md").is_file()
        assert not (workspace / "answer.md").exists()
        store = SessionStore(base_dir=config)
        assert store.latest_session_for_cwd(str(target.resolve())).turn_count == 1
        assert store.latest_session_for_cwd(str(workspace.resolve())) is None
    finally:
        cli.close()
        endpoints.stop()


@pytest.mark.skipif(shutil.which("zsh") is None, reason="zsh not on PATH")
def test_shell_follows_the_chat_workspace_after_exit(tmp_path: Path) -> None:
    """zsh launches the chat as a user does: after /project and /exit it stands in it."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = tmp_path / "目标 repo"
    target.mkdir()
    subprocess.run(["git", "init", "-q", str(target)], check=True)
    endpoints = ScriptedTurnEndpoints()
    config = tmp_path / "config"
    env = {**_chat_env(config, endpoints), "HOME": str(tmp_path)}
    cli = PtyCli([], env=env, cwd=workspace, foreground=True, command=["zsh", "-f", "-i"])
    try:
        cli.send(f"'{sys.executable}' -m snow_agent agent chat; echo \"SNOW-RC=$?\"\r")
        cli.wait_for("Message Snow")
        _submit(cli, "/project")
        cli.wait_for("✓ Standalone workspace")
        cli.wait_for("ctrl+r refresh")
        cli.wait_for("目标 repo")
        cli.send_and_wait("目标", "1/1 · workspaces")
        switched = len(cli.raw_output())
        cli.send("\r")
        cli.wait_for(re.compile(r"~/目标 repo.*· auto"), after=switched)
        exited = len(cli.raw_output())
        _submit(cli, "/exit")
        cli.wait_for("SNOW-RC=0")
        if "To stay in the chat's workspace" in cli.screen_text(after=exited):
            pytest.skip("this terminal does not accept injected input")
        cli.send('echo "SHELL-PWD=$PWD"\r')
        cli.wait_for(f"SHELL-PWD={target.resolve()}", after=exited, timeout=15.0)
    finally:
        cli.close()
        endpoints.stop()


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not on PATH")
@pytest.mark.parametrize("color_system", ["256", "truecolor"])
def test_tmux_drag_during_stream_preserves_mixed_width_text(
    tmp_path: Path, color_system: str
) -> None:
    """The grid can change several times between consecutive PTY size reports."""
    prompt = "拖拽测试 " + "检查当前分支和工作区状态 " * 3 + "最后回到原分支"
    replies = [
        f"第{i:02}段 先阅读技能说明，然后检查各仓库当前状态。"
        "The quick brown fox jumps over the lazy dog. 继续。"
        for i in range(1, 9)
    ]

    class Stream(LocalEndpoints):
        def chat_stream_chunks(self, body: dict) -> list[str]:
            return [
                _sse_delta({"reasoning_content": "Checking the repositories."}),
                *[_sse_delta({"content": line + "\n\n"}) for line in replies],
                _sse_delta({}, finish_reason="stop"),
                "data: [DONE]\n\n",
            ]

    endpoints = Stream()
    endpoints.chunk_pause = 0.16
    try:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        config = tmp_path / "config"
        _chat_env(config, endpoints)
        launch = shlex.join([
            "env", f"SNOW_AGENT_CONFIG_DIR={config}", "NO_PROXY=127.0.0.1,localhost",
            f"TEXTUAL_COLOR_SYSTEM={color_system}",
            sys.executable, "-m", "snow_agent", "agent", "chat",
        ])
        _tmux("new-session", "-d", "-x", "120", "-y", "34", "-s", "inline",
              "-c", str(workspace), f"echo SHELL-MARKER && exec {launch}")
        _tmux_wait_pane("/workspace")
        _tmux_submit(prompt)
        _tmux_wait_pane("第01段")

        def check_page(width: int) -> None:
            full = _tmux_wait_pane(
                "第08段", history=4000,
                ready=lambda pane: pane.splitlines().count(_live_rule(width)) == 2,
            )
            markers = [
                "SHELL-MARKER", "snow-agent ", "❯ " + prompt, "Checking the repositories.", *replies
            ]
            previous = -1
            for marker in markers:
                # capture-pane trims trailing spaces. A single expected
                # space can be a row break, but may not vanish inside a row.
                pattern = r"\n?".join(r"[ \n]" if c == " " else re.escape(c) for c in marker)
                matches = list(re.finditer(pattern, full))
                assert len(matches) == 1, (marker, full)
                assert matches[0].start() > previous, full
                previous = matches[0].start()
            joined = full.replace("\n", "")
            assert joined.count("拖拽测试") == 1, full
            assert joined.count("第") == len(replies), full
            assert full.count("❯ Message Snow") == 1, full

        for width in range(118, 59, -2):
            _tmux("resize-window", "-t", "inline", "-x", str(width), "-y", str(14 + width // 6))
            time.sleep(0.035)
            if color_system == "truecolor" and width == 62:
                # Settle once with a space at the fold before dragging on.
                check_page(width)
        check_page(60)
        for width in range(63, 121, 3):
            _tmux("resize-window", "-t", "inline", "-x", str(width), "-y", "34")
            time.sleep(0.035)
        check_page(120)
    finally:
        _tmux("kill-server", check=False)
        endpoints.stop()


#: One turn of wide characters only, at 100 columns (GitHub issue #24). The
#: page reserves the last column, so a row of it holds 49 of their characters
#: in 98 cells and never has room for the next one: a row that is a single
#: character is the orphan of a row the page folded a second time.
_WIDE_PROMPT = "wrap wide text"
_WIDE_PHRASE = "不包含文件里没有写明的送达时间：承运商名称和预计送达日期"
_WIDE_PARAGRAPH = (
    "物流状态说明：包裹已到达目的城市的分拨中心，预计在下一个工作日安排派送，"
    "但是系统提示" + _WIDE_PHRASE + "都需要以承运商的正式通知为准，"
    "如果超过三天仍然没有更新，请联系客服并提供运单号码，我们会继续核查。"
    + "补充说明：夜间时段的查询量比较大，延迟刷新属于正常现象，请稍后再次查看。" * 25
)
#: The body of the fenced ``text`` block: one line, its rows behind the ``│ `` rail.
_WIDE_CODE_LINE = "承运商名称和预计送达日期都需要以承运商的正式通知为准，" * 8
_CODE_RAIL = ["│", " "]


class _WideAnswerEndpoints(LocalEndpoints):
    """One turn that streams a long Chinese paragraph and a fenced code line.

    Both are wide characters without a space or a newline, in pieces of twelve
    characters with a pause after each, the way a model streams prose.
    """

    def __init__(self) -> None:
        super().__init__()
        self.chunk_pause = 0.01

    def chat_stream_chunks(self, body: dict) -> list[str]:
        def pieces(text: str) -> list[str]:
            return [
                _sse_delta({"content": text[at : at + 12]}) for at in range(0, len(text), 12)
            ]

        return [
            *pieces(_WIDE_PARAGRAPH),
            _sse_delta({"content": "\n\n"}),
            _sse_delta({"content": "```text\n"}),
            *pieces(_WIDE_CODE_LINE),
            _sse_delta({"content": "\n```\n"}),
            _sse_delta({}, finish_reason="stop"),
            "data: [DONE]\n\n",
        ]


def _cells_text(cells: list[str]) -> str:
    """The characters of modeled cells; the second cell of a wide one is empty."""
    return "".join(cell for cell in cells if cell != "")


def _first_cells(cells: list[str]) -> int:
    """Cells the first character of ``cells`` takes."""
    return 2 if len(cells) > 1 and cells[1] == "" else 1


def _rows_around(rows: list[list[str]], index: int) -> str:
    """Row ``index`` with its neighbors, for an assertion message."""
    lines = []
    for at in range(max(0, index - 1), min(len(rows), index + 2)):
        text = _cells_text(rows[at])
        shown = f"{text[:16]}…{text[-16:]}" if len(text) > 32 else text
        lines.append(f"  row {at} ({len(rows[at])} cells): {shown}")
    return "\n".join(lines)


def _assert_rows_fill_page(rows: list[list[str]], limit: int, *, where: str) -> None:
    """Rows of one text of wide characters without a space, on a page of ``limit`` cells.

    Every row fits the page and holds more than one character, and where the
    text goes on in the next row its first character had no room on this one.
    A row the page folded a second time breaks this: one lone character on a
    row of its own, above a row that would have fitted on the row before it.
    """
    for index, cells in enumerate(rows):
        assert len(cells) <= limit, (
            f"{where}: row {index} takes {len(cells)} cells, more than the {limit} a row of "
            f"the page may fill:\n{_rows_around(rows, index)}"
        )
        assert len(_cells_text(cells)) > 1, (
            f"{where}: row {index} is a lone wide character, the orphan of a row the page "
            f"folded again:\n{_rows_around(rows, index)}"
        )
    for index in range(len(rows) - 1):
        free = limit - len(rows[index])
        assert free < _first_cells(rows[index + 1]), (
            f"{where}: row {index + 1} begins with a character that fitted on the row before "
            f"it ({len(rows[index])} cells, {free} free):\n{_rows_around(rows, index + 1)}"
        )


def _answer_rows(vt: _ModeledInlineTerminal, cols: int) -> list[_VtRow]:
    """Rows the terminal shows between the user prompt and the composer.

    After the exit the composer is erased, so the transcript then ends at its
    last non-blank row.
    """
    rows = vt.scrollback + vt.screen
    texts = [row.text() for row in rows]
    start = texts.index(f"❯ {_WIDE_PROMPT}")
    end = len(rows)
    for index in range(start + 1, len(rows)):
        if texts[index] == _live_rule(cols):
            end = index
            break
    else:
        while end > start + 1 and not texts[end - 1]:
            end -= 1
    return rows[start + 1 : end]


def _assert_wide_answer_kept(rows: list[_VtRow], page: int, *, where: str) -> list[str]:
    """The wide answer fills the page and lost nothing; the row texts as shown."""
    texts = [row.text() for row in rows]
    for index, row in enumerate(rows):
        assert len(row.cells) <= page and not row.soft_wrapped, (
            f"{where}: row {index} takes {len(row.cells)} cells or reached the last column; "
            f"a row of the page may fill {page}:\n{_rows_around([r.cells for r in rows], index)}"
        )
    cap = texts.index("╭─")
    assert texts[-1].startswith("Total time: ") and texts[-2] == "", texts
    block = rows[cap + 1 : -3]
    assert texts[0] == "" and texts[cap - 1] == "" and texts[-3] == "╰─", texts
    paragraph = [row.cells for row in rows[1 : cap - 1]]
    assert all(texts[1 : cap - 1]), texts
    # The body sits behind the two-cell ``│ `` rail; the orphan of a row the
    # page folded again has no rail.
    code = [row.cells[2:] if row.cells[:2] == _CODE_RAIL else row.cells for row in block]
    assert "".join(map(_cells_text, paragraph)) == _WIDE_PARAGRAPH, f"{where}: paragraph"
    assert "".join(map(_cells_text, code)) == _WIDE_CODE_LINE, f"{where}: code block"
    # The paragraph wraps at least four times, the code line at least three.
    assert len(paragraph) >= 5 and len(code) >= 4, (len(paragraph), len(code))
    _assert_rows_fill_page(paragraph, page, where=f"{where} paragraph")
    _assert_rows_fill_page(code, page - 2, where=f"{where} code block")
    assert all(row.cells[:2] == _CODE_RAIL for row in block), texts
    return texts


def test_inline_wide_rows_keep_their_breaks_from_live_page_to_scrollback(
    tmp_path: Path,
) -> None:
    """Chinese prose and a fenced code line at 100 columns never fold twice.

    The live page reserves the last column, so one of its rows fills at most
    99 cells. Rows used to be rendered to all 100: the page folded each again
    into 49 characters and a second row holding one orphan character, and the
    scrollback kept the rows unfolded (GitHub issue #24). Every row the
    terminal shows must fit the page and break only where the next character
    did not fit - on the live page, and after the rows left it.
    """
    cols, height = 100, 30
    page = cols - 1
    endpoints = _WideAnswerEndpoints()
    config_dir = tmp_path / "config"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    cli = PtyCli(
        ["agent", "chat"],
        env=_chat_env(config_dir, endpoints),
        cwd=workspace,
        foreground=True,
    )
    assert cli._master is not None
    master_fd = cli._master

    def respond(payload: bytes) -> None:
        if cli._master is not None:
            try:
                os.write(cli._master, payload)
            except OSError:
                pass

    def idle() -> bool:
        """No turn runs: the composer shows no activity row, the cursor is on the input."""
        lines = vt.viewport_lines()
        rules = [index for index, line in enumerate(lines) if line == _live_rule(cols)]
        return (
            len(rules) == 2
            and "/workspace" in lines[rules[1] + 1]
            and "❯ Message Snow" in lines[vt.cur_y]
        )

    vt = _ModeledInlineTerminal(cols, height, respond)
    try:
        _set_pty_winsz(master_fd, cols, height)
        cursor = _wait_vt(cli, vt, 0, idle)
        start = len(cli.raw_output())
        _submit(cli, _WIDE_PROMPT)
        _wait_plain_after(cli, "╰─", start)
        cursor = _wait_vt(cli, vt, cursor, lambda: "╰─" in vt.full_text() and idle())
        _settled_length(cli)
        cursor = _pump_vt(cli, vt, cursor, duration=0.0)

        live = _answer_rows(vt, cols)
        shown = _assert_wide_answer_kept(live, page, where="live page")
        # The answer outgrew the page: its first rows already left for the
        # scrollback while the code block is still on the page.
        scrolled = "".join(row.text() for row in vt.scrollback)
        assert f"❯ {_WIDE_PROMPT}" in scrolled and shown[1] in scrolled, (
            f"no row of the paragraph left the page; scrollback:\n{scrolled}"
        )
        assert any(line.startswith("│ ") for line in vt.viewport_lines())

        _submit(cli, "/exit")
        assert cli.wait_exit(timeout=10) == 0
        cursor = _pump_vt(cli, vt, cursor, duration=0.1)
        _assert_clean_exit_tail(cli.raw_output())
        final = _answer_rows(vt, cols)
        assert _assert_wide_answer_kept(final, page, where="after the exit") == shown
    finally:
        cli.close()
        endpoints.stop()


def test_inline_task_list_details_and_return_to_chat(tmp_path: Path, snow_config: Path) -> None:
    from snow_agent.core import delegation

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    task = delegation.submit_task(
        cwd=str(workspace), agent="snow", workflow="free", input_text="Check project",
        title="Check project", idempotency_key="inspect",
    )
    endpoints = LocalEndpoints()
    cli = PtyCli(["agent", "chat"], env=_chat_env(snow_config, endpoints), cwd=workspace)
    try:
        _wait_plain_after(cli, _IDLE_FRAME_RE, 0)
        _submit(cli, "/task codex")
        _wait_plain(cli, "⎿  Usage: /task <agent> <prompt>")
        cli.send(_CTRL_C)
        _wait_plain(cli, "Draft cleared")
        _submit(cli, "/task-list")
        _wait_plain(cli, "Check project")
        cli.send("\r")
        _wait_plain(cli, "Workflow")
        _wait_plain(cli, task["task_id"])
        pos = len(_plain(cli))
        cli.send(_CTRL_C)
        _wait_plain_after(cli, "enter details", pos)
        pos = len(_plain(cli))
        cli.send(_ESC)
        _wait_plain_after(cli, _IDLE_FRAME_RE, pos)
        _submit(cli, "/exit")
        assert cli.wait_exit(timeout=10) == 0
        assert endpoints.chat_requests == []
        _assert_clean_exit_tail(cli.raw_output())
    finally:
        cli.close()
        endpoints.stop()


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not on PATH")
def test_tmux_side_tool_chain_in_scrollback(tmp_path: Path) -> None:
    """A real Bash call, expanded tool output and final text share the question's rail."""
    endpoints = _BashTurnEndpoints()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = tmp_path / "config"
    _chat_env(config, endpoints)
    launch = shlex.join([
        "env", "-u", "http_proxy", "-u", "https_proxy", "-u", "all_proxy",
        f"SNOW_AGENT_CONFIG_DIR={config}", "NO_PROXY=127.0.0.1,localhost",
        sys.executable, "-m", "snow_agent", "agent", "chat", "--cwd", str(workspace),
    ])
    try:
        _tmux("new-session", "-d", "-x", "85", "-y", "24", "-s", "inline", launch)
        _tmux_wait_pane("Message Snow")
        _tmux_submit("/btw inspect checks")
        pane = _tmux_wait_pane("Bash while")
        assert all(line.startswith("│") for line in pane.splitlines() if "Bash " in line)
        _tmux_type("draft stays here", pause=0)
        _tmux_wait_pane("draft stays here")
        (workspace / "go").touch()
        _tmux_wait_pane("Both checks finished.")
        _tmux_key("C-o", pause=0)
        pane = _tmux_wait_pane("first trace 00", history=300)
        assert pane.count("/btw inspect checks") == pane.count("Both checks finished.") == 1
        assert "draft stays here" in pane
        start = pane.index("│ ❯ /btw")
        end = pane.index("Both checks finished.")
        rows = pane[start:end].splitlines()
        assert all(row.startswith("│") for row in rows), pane
        assert "│  FIRST" in pane and "│  SECOND" in pane
        _tmux_key("C-o", pause=0)
        _tmux_wait_pane("Both checks finished.", ready=lambda text: "tool-detail" not in text)
    finally:
        (workspace / "go").touch()
        _tmux("kill-server", check=False)
        endpoints.stop()
