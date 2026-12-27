"""Desktop notifications: terminal sequences and the rules of each entry point.

Nothing reaches a terminal. ``delivered`` makes the module believe it runs in
iTerm2 and records the ``(body, title)`` of each notification it hands
over; ``terminal`` records the raw sequence a terminal with its own
notifications receives instead.
"""

from __future__ import annotations

import base64
import io
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from snow_agent.core import agent_notify
from snow_agent.core.agent_loop import TurnCancelled, TurnFailed, TurnFinished
from snow_agent.core.agent_notify import (
    notify_chat_goal,
    notify_chat_turn,
    notify_run_finished,
    post_notification,
)
from snow_agent.core.errors import SnowError
from snow_agent.core.model_adapter import TextDelta as AdapterTextDelta

# The CLI acceptance seams: an isolated models.yaml and workspace, scripted
# sessions and adapters, and the run_cli helper.
from test_agent_cli import cli, models_yaml, scripted_session, workspace  # noqa: F401
from test_agent_goal_cli import StepAdapter, adapter_scripts  # noqa: F401


def _in_terminal(monkeypatch: pytest.MonkeyPatch, program: str) -> None:
    """Run outside tmux and screen inside the terminal ``TERM_PROGRAM`` names."""
    for name in ("TMUX", "STY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TERM_PROGRAM", program)


def _on_a_mac(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the module believe it runs on a Mac with the switch left on."""
    monkeypatch.setattr(agent_notify, "_SUPPORTED", True)
    monkeypatch.delenv("SNOW_AGENT_NOTIFY", raising=False)


def _decode(sequence: str) -> tuple[str, str]:
    """The ``(body, title)`` an iTerm2 notification sequence carries."""
    payload = sequence.removeprefix("\x1b]1337;Notification=").removesuffix("\x1b\\")
    fields = dict(part.split("=", 1) for part in payload.split(";"))
    assert fields.keys() <= {"title", "message"}
    body = base64.b64decode(fields["message"]).decode()
    title = base64.b64decode(fields.get("title", "")).decode()
    return body, title


def record_notifications(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Make the module believe it runs in iTerm2 and record what it tells it.

    Returns the ``(body, title)`` of each notification, whatever terminal
    runs the test suite.
    """
    posted: list[tuple[str, str]] = []
    _in_terminal(monkeypatch, "iTerm.app")
    _on_a_mac(monkeypatch)
    monkeypatch.setattr(
        agent_notify, "_write_tty", lambda sequence: not posted.append(_decode(sequence))
    )
    return posted


@pytest.fixture
def delivered(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Record each ``(body, title)`` a terminal with its own notifications gets."""
    return record_notifications(monkeypatch)


@pytest.fixture
def terminal(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Make the module believe it runs on a Mac and collect what the terminal gets."""
    written: list[str] = []
    _on_a_mac(monkeypatch)
    monkeypatch.setattr(
        agent_notify, "_write_tty", lambda sequence: not written.append(sequence)
    )
    return written


def _unexpected_tty(sequence: str) -> bool:
    raise AssertionError(f"a sequence reached a terminal that cannot post it: {sequence!r}")


def _rich(body: str, title: str = "") -> str:
    """The sequence iTerm2 turns into a notification with a title of its own."""
    parts = [f"title={base64.b64encode(title.encode()).decode()}"] if title else []
    parts.append(f"message={base64.b64encode(body.encode()).decode()}")
    return "\x1b]1337;Notification=" + ";".join(parts) + "\x1b\\"


class _TerminalStdout:
    """stdout that reports a terminal while still writing to the stream behind it."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def isatty(self) -> bool:
        return True

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _error(code: str) -> SnowError:
    return SnowError(code, "message", next_steps=("step",))


# ---- terminals that post the notification themselves -----------------------------


def test_iterm_gets_a_notification_with_its_own_title(
    terminal: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _in_terminal(monkeypatch, "iTerm.app")

    assert post_notification('  said "hi"\n ', title="ws") is True

    assert terminal == [
        "\x1b]1337;Notification=title=d3M="
        ";message=c2FpZCAiaGki\x1b\\"
    ]


@pytest.mark.parametrize(
    ("reply", "title", "body"),
    [
        ("## 修复浏览器操作引导\n这轮共修改 14 个文件。", "修复浏览器操作引导", "这轮共修改 14 个文件。"),
        (
            "已改 [作品描述](episodes/a(b)/publish.md#标题)，标题没动。去掉了示例。",
            "已改 作品描述，标题没动。",
            "去掉了示例。",
        ),
        ("Done. All checks passed.", "Done.", "All checks passed."),
        ("收到。稍后确认。", "", "收到。稍后确认。"),
        ("已提交。", "", "已提交。"),
        ("很" * 41 + "。后文", "", "很" * 41 + "。后文"),
    ],
)
def test_iterm_uses_only_reply_content(
    terminal: list[str], monkeypatch: pytest.MonkeyPatch, reply: str, title: str, body: str
) -> None:
    _in_terminal(monkeypatch, "iTerm.app")
    monkeypatch.setattr(agent_notify.sys, "stdout", _TerminalStdout(io.StringIO()))

    assert notify_chat_turn("finished", reply=reply)
    assert notify_run_finished(None, reply=reply)
    assert terminal == [_rich(body, title)] * 2


@pytest.mark.parametrize("program", ["ghostty", "WezTerm", "kitty"])
def test_osc9_terminals_get_the_message(
    terminal: list[str], monkeypatch: pytest.MonkeyPatch, program: str
) -> None:
    _in_terminal(monkeypatch, program)

    assert post_notification("Reply finished") is True
    assert notify_chat_turn("finished", reply="## Test results\nAll good.") is True
    assert notify_chat_goal("paused", objective="test") is True

    assert terminal == [
        "\x1b]9;Reply finished\x1b\\",
        "\x1b]9;Test results · All good.\x1b\\",
        "\x1b]9;Goal paused · test\x1b\\",
    ]


@pytest.mark.parametrize(
    ("program", "multiplexer"),
    [
        ("Apple_Terminal", None),
        ("vscode", None),
        ("", None),
        ("iTerm.app", "TMUX"),
        ("WezTerm", "STY"),
    ],
)
def test_other_terminals_and_multiplexers_get_nothing(
    terminal: list[str], monkeypatch: pytest.MonkeyPatch, program: str, multiplexer: str | None
) -> None:
    """A terminal that cannot post the notification itself is told nothing."""
    _in_terminal(monkeypatch, program)
    monkeypatch.setattr(agent_notify, "_write_tty", _unexpected_tty)
    if multiplexer is not None:
        monkeypatch.setenv(multiplexer, "/tmp/socket,1,0")

    assert post_notification("Reply finished") is False

    assert terminal == []


def test_a_terminal_that_cannot_be_written_gets_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _in_terminal(monkeypatch, "iTerm.app")
    _on_a_mac(monkeypatch)
    monkeypatch.setattr(agent_notify, "_write_tty", lambda sequence: False)

    assert post_notification("Reply finished") is False


def test_the_switch_also_keeps_the_terminal_sequence_out(
    terminal: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _in_terminal(monkeypatch, "iTerm.app")
    monkeypatch.setenv("SNOW_AGENT_NOTIFY", "0")

    assert post_notification("Reply finished") is False

    assert terminal == []


def test_the_text_cannot_end_the_sequence_early(
    terminal: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _in_terminal(monkeypatch, "ghostty")

    assert post_notification('done\x1b\\\x07\tbell', title="w\x07s") is True

    # A numeric prefix must stay text, too.
    assert post_notification("4;1;50") is True
    assert terminal == ["\x1b]9;ws · done\\ bell\x1b\\", "\x1b]9; 4;1;50\x1b\\"]


def test_long_text_is_cut_and_control_characters_are_dropped(
    terminal: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _in_terminal(monkeypatch, "iTerm.app")

    body = 'said "hi"\x00 ' + "x" * 300
    title = "ws\x00name" + "y" * 80

    assert post_notification(body, title=title) is True

    assert terminal == [_rich('said "hi" ' + "x" * 189 + "…", "wsname" + "y" * 34)]


def test_the_sequence_reaches_the_terminal_device_itself(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    master, slave = os.openpty()
    try:
        monkeypatch.setattr(agent_notify, "_TTY", os.ttyname(slave))

        assert agent_notify._write_tty("\x1b]9;hi\x1b\\") is True

        assert os.read(master, 64) == b"\x1b]9;hi\x1b\\"
    finally:
        os.close(master)
        os.close(slave)
    monkeypatch.setattr(agent_notify, "_TTY", str(tmp_path / "no-tty"))

    assert agent_notify._write_tty("x") is False


def test_a_failed_write_never_reaches_the_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    def lost(fd: int, data: bytes) -> int:
        raise OSError("terminal went away")

    master, slave = os.openpty()
    try:
        monkeypatch.setattr(agent_notify, "_TTY", os.ttyname(slave))
        monkeypatch.setattr(agent_notify.os, "write", lost)

        assert agent_notify._write_tty("\x1b]9;hi\x1b\\") is False
    finally:
        os.close(master)
        os.close(slave)


def test_chat_and_run_rules_feed_the_terminal_the_same_news(
    terminal: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _in_terminal(monkeypatch, "iTerm.app")

    assert notify_chat_turn("failed", error=_error("model_rate_limited")) is True
    assert notify_chat_turn("cancelled") is False
    assert notify_chat_goal("achieved") is True
    monkeypatch.setattr(agent_notify.sys, "stdout", _TerminalStdout(io.StringIO()))
    assert notify_run_finished(None, subject="Goal") is True
    assert notify_run_finished(_error("goal_cancelled"), subject="Goal") is False

    assert terminal == [
        _rich("Turn failed [model_rate_limited]", ""),
        _rich("Goal achieved", ""),
        _rich("Goal finished", ""),
    ]


# ---- platforms and the switch ----------------------------------------------------


def test_other_platforms_and_the_switch_stay_silent(
    monkeypatch: pytest.MonkeyPatch, delivered: list[tuple[str, str]]
) -> None:
    monkeypatch.setattr(agent_notify, "_SUPPORTED", False)
    assert post_notification("Task finished") is False
    monkeypatch.setattr(agent_notify, "_SUPPORTED", True)
    for value in ("0", "off", "FALSE", " no "):
        monkeypatch.setenv("SNOW_AGENT_NOTIFY", value)
        assert post_notification("Task finished") is False
    assert delivered == []
    monkeypatch.setenv("SNOW_AGENT_NOTIFY", "1")
    assert post_notification("Task finished") is True
    assert delivered == [("Task finished", "")]


def test_a_body_without_printable_text_is_dropped(delivered: list[tuple[str, str]]) -> None:
    assert post_notification(" \n\t\x00") is False
    assert post_notification("", title="ws") is False
    assert delivered == []


# ---- agent run ------------------------------------------------------------------


def test_run_finished_needs_a_terminal_stdout(
    monkeypatch: pytest.MonkeyPatch, delivered: list[tuple[str, str]], tmp_path: Path
) -> None:
    piped, terminal = io.StringIO(), _TerminalStdout(io.StringIO())
    monkeypatch.setattr(agent_notify.sys, "stdout", piped)
    assert notify_run_finished(None) is False
    monkeypatch.setattr(agent_notify.sys, "stdout", terminal)
    assert notify_run_finished(None) is True
    assert delivered == [("Task finished", "")]
    monkeypatch.chdir(tmp_path)
    assert notify_run_finished(None) is True
    assert delivered[-1] == ("Task finished", "")


def test_run_failed_reports_the_code_unless_the_person_stopped_it(
    monkeypatch: pytest.MonkeyPatch, delivered: list[tuple[str, str]]
) -> None:
    monkeypatch.setattr(agent_notify.sys, "stdout", _TerminalStdout(io.StringIO()))
    assert notify_run_finished(_error("model_auth_failed")) is True
    assert notify_run_finished(_error("goal_cancelled"), subject="Goal") is False
    assert notify_run_finished(None, subject="Goal") is True
    assert delivered == [
        ("Task failed [model_auth_failed]", ""),
        ("Goal finished", ""),
    ]


# ---- agent chat -----------------------------------------------------------------


def test_chat_turn_announces_the_reply_itself_or_the_failure(
    delivered: list[tuple[str, str]],
) -> None:
    assert notify_chat_turn("finished", reply="All good.") is True
    assert notify_chat_turn("failed", error=_error("model_rate_limited")) is True
    assert notify_chat_turn("cancelled", reply="half said") is False
    assert notify_chat_turn("failed") is True
    assert delivered == [
        ("All good.", ""),
        ("Turn failed [model_rate_limited]", ""),
        ("Turn failed", ""),
    ]


@pytest.mark.parametrize("reply", ["", "   \n\t", "```python\nprint(1)\n```"])
def test_a_turn_without_readable_text_keeps_the_plain_label(
    delivered: list[tuple[str, str]], reply: str
) -> None:
    assert notify_chat_turn("finished", reply=reply) is True
    assert delivered == [("Reply finished", "")]


def test_the_reply_is_abbreviated_to_fit_the_banner(delivered: list[tuple[str, str]]) -> None:
    """Code blocks, heading markers and emphasis are dropped; the rest is one
    abbreviated line of at most 200 characters ending in an ellipsis."""
    reply = (
        "## 结论\n\n**可以。** `agent_notify.py` 已改好。\n\n```python\nprint(1)\n```\n\n"
        "后文不再重要。"
    ) + "细" * 300

    assert notify_chat_turn("finished", reply=reply) is True

    ((body, title),) = delivered
    assert title == ""
    assert body.startswith("结论 可以。 agent_notify.py 已改好。 后文不再重要。细细细")
    assert len(body) == 200 and body.endswith("…")


def test_the_goal_names_its_objective_after_the_state(
    delivered: list[tuple[str, str]],
) -> None:
    for status in ("working", "verifying"):
        assert notify_chat_goal(status, objective="make it so") is False
    for status in ("achieved", "failed", "paused"):
        assert notify_chat_goal(status, objective="make it so") is True
    assert notify_chat_goal("paused") is True
    assert delivered == [
        ("make it so", "Goal achieved"),
        ("make it so", "Goal failed"),
        ("make it so", "Goal paused"),
        ("Goal paused", ""),
    ]


def test_a_long_objective_leaves_room_for_the_goal_state(
    delivered: list[tuple[str, str]],
) -> None:
    assert notify_chat_goal("achieved", objective="目标" * 300) is True
    ((body, title),) = delivered
    assert title == "Goal achieved"
    assert body.startswith("目标" * 10) and body.endswith("…")
    assert len(body) == 200


# ---- the CLI entry points -------------------------------------------------------


def _terminal_stdout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pretend the person launched the command from a terminal."""
    monkeypatch.setattr(sys, "stdout", _TerminalStdout(sys.stdout))


def _run_args(models_yaml: Path, workspace: Path, *extra: str) -> tuple[str, ...]:
    return ("agent", "run", *extra, "--config", str(models_yaml), "--cwd", str(workspace))


def test_agent_run_tells_the_terminal_when_the_task_ends(
    models_yaml: Path, workspace: Path, scripted_session, capsys, monkeypatch
) -> None:
    posted = record_notifications(monkeypatch)
    _terminal_stdout(monkeypatch)
    scripted_session([AdapterTextDelta("Just talking"), TurnFinished("all good", ())])

    code, out, err = cli(capsys, *_run_args(models_yaml, workspace, "Say something"))

    assert code == 0 and err == "" and "all good" in out
    assert posted == [("all good", "")]


def test_agent_run_leaves_its_output_alone_when_iterm_posts_the_notification(
    models_yaml: Path, workspace: Path, scripted_session, capsys, monkeypatch
) -> None:
    """The sequence goes to the terminal device, never into the text on stdout."""
    written: list[str] = []
    _in_terminal(monkeypatch, "iTerm.app")
    _on_a_mac(monkeypatch)
    monkeypatch.setattr(agent_notify, "_write_tty", lambda sequence: not written.append(sequence))
    _terminal_stdout(monkeypatch)
    scripted_session([AdapterTextDelta("Just talking"), TurnFinished("all good", ())])

    code, out, err = cli(capsys, *_run_args(models_yaml, workspace, "Say something"))

    assert code == 0 and err == "" and "all good" in out
    assert "\x1b" not in out
    assert written == [_rich("all good", "")]


def test_agent_run_stays_silent_in_a_terminal_without_its_own_notifications(
    models_yaml: Path, workspace: Path, scripted_session, capsys, monkeypatch
) -> None:
    """IDE terminals and the rest are told nothing; the run itself is unaffected."""
    _in_terminal(monkeypatch, "vscode")
    _on_a_mac(monkeypatch)
    monkeypatch.setattr(agent_notify, "_write_tty", _unexpected_tty)
    _terminal_stdout(monkeypatch)
    scripted_session([AdapterTextDelta("Just talking"), TurnFinished("all good", ())])

    code, out, err = cli(capsys, *_run_args(models_yaml, workspace, "Say something"))

    assert code == 0 and err == "" and "all good" in out


def test_agent_run_announces_a_failure_with_its_code(
    models_yaml: Path, workspace: Path, scripted_session, capsys, monkeypatch
) -> None:
    posted = record_notifications(monkeypatch)
    _terminal_stdout(monkeypatch)
    scripted_session(
        [TurnFailed("model_auth_failed", "rejected.", ("Check the key.",), ())]
    )

    code, _, err = cli(capsys, *_run_args(models_yaml, workspace, "task text"))

    assert code == 1 and "model_auth_failed" in err
    assert posted == [("Task failed [model_auth_failed]", "")]


def test_agent_run_stays_silent_without_a_terminal(
    models_yaml: Path, workspace: Path, scripted_session, capsys, monkeypatch
) -> None:
    """Pipes launch runs too: the delegation worker, other programs, agents."""
    posted = record_notifications(monkeypatch)
    scripted_session([AdapterTextDelta("Just talking"), TurnFinished("all good", ())])

    code, out, _ = cli(capsys, *_run_args(models_yaml, workspace, "Say something"))

    assert code == 0 and "all good" in out
    assert posted == []


def test_agent_run_stays_silent_when_switched_off_or_stopped_by_the_person(
    models_yaml: Path, workspace: Path, scripted_session, capsys, monkeypatch
) -> None:
    posted = record_notifications(monkeypatch)
    _terminal_stdout(monkeypatch)
    monkeypatch.setenv("SNOW_AGENT_NOTIFY", "0")
    scripted_session([AdapterTextDelta("Just talking"), TurnFinished("all good", ())])
    assert cli(capsys, *_run_args(models_yaml, workspace, "Say something"))[0] == 0

    monkeypatch.delenv("SNOW_AGENT_NOTIFY")
    scripted_session([TurnCancelled(())])
    code, _, err = cli(capsys, *_run_args(models_yaml, workspace, "task text"))

    assert code == 1 and "turn_cancelled" in err
    assert posted == []


def test_agent_run_goal_announces_an_achieved_goal(
    models_yaml: Path, workspace: Path, adapter_scripts, capsys, monkeypatch
) -> None:
    posted = record_notifications(monkeypatch)
    _terminal_stdout(monkeypatch)
    adapter_scripts(lambda entry: StepAdapter(entry, [("say", "nothing to write")]))

    code, _, err = cli(
        capsys,
        *_run_args(
            models_yaml, workspace, "make it so", "--goal", "--check", "true", "--no-review"
        ),
    )

    assert code == 0 and err == ""
    assert posted == [("make it so", "Goal finished")]
