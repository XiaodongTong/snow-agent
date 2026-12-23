"""Desktop notifications: osascript delivery and the rules of each entry point.

The real ``osascript`` is never spawned. ``delivered`` makes the module believe
it runs on a Mac and records what the desktop would receive; the delivery
tests replace ``subprocess.run`` instead to check the script being handed over.
"""

from __future__ import annotations

import io
import subprocess
import sys
import threading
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


def record_notifications(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Make the module believe it runs on a Mac and record what it would post."""
    monkeypatch.setattr(agent_notify, "_SUPPORTED", True)
    monkeypatch.delenv("SNOW_AGENT_NOTIFY", raising=False)
    posted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        agent_notify, "_post", lambda body, subtitle: not posted.append((body, subtitle))
    )
    return posted


@pytest.fixture
def delivered(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Record each ``(body, subtitle)`` a macOS desktop would receive."""
    return record_notifications(monkeypatch)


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


# ---- delivery -------------------------------------------------------------------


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


def test_post_hands_a_quoted_script_to_osascript(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[dict[str, Any]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> Any:
        calls.append({"argv": argv, **kwargs})
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(agent_notify, "_SUPPORTED", True)
    monkeypatch.delenv("SNOW_AGENT_NOTIFY", raising=False)
    monkeypatch.setattr(agent_notify.subprocess, "run", fake_run)
    body = '  said "hi"\nand \\ this\x07 ' + "x" * 300

    assert post_notification(body, subtitle="ws\x00name") is True

    assert len(calls) == 1
    argv = calls[0]["argv"]
    assert argv[:2] == ["/usr/bin/osascript", "-e"]
    assert argv[2] == (
        'display notification "said \\"hi\\" and \\\\ this '
        + "x" * 179
        + '" with title "snow-agent" subtitle "wsname"'
    )
    assert calls[0]["stdin"] is subprocess.DEVNULL
    assert calls[0]["stdout"] is subprocess.DEVNULL
    assert calls[0]["stderr"] is subprocess.DEVNULL
    assert calls[0]["timeout"] == agent_notify._TIMEOUT_SECONDS
    assert calls[0]["check"] is False


def test_post_failures_never_reach_the_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_notify, "_SUPPORTED", True)
    monkeypatch.delenv("SNOW_AGENT_NOTIFY", raising=False)
    for outcome in (OSError("no osascript"), subprocess.TimeoutExpired("osascript", 5)):
        monkeypatch.setattr(
            agent_notify.subprocess,
            "run",
            lambda *a, _outcome=outcome, **k: (_ for _ in ()).throw(_outcome),
        )
        assert post_notification("Task finished") is False
    monkeypatch.setattr(
        agent_notify.subprocess, "run", lambda argv, **k: subprocess.CompletedProcess(argv, 1)
    )
    assert post_notification("Task finished") is False


def test_a_body_without_printable_text_is_dropped(delivered: list[tuple[str, str]]) -> None:
    assert post_notification(" \n\t\x00") is False
    assert post_notification("", subtitle="ws") is False
    assert delivered == []


def test_background_delivery_leaves_the_caller_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(agent_notify, "_SUPPORTED", True)
    monkeypatch.delenv("SNOW_AGENT_NOTIFY", raising=False)
    done = threading.Event()
    threads: list[threading.Thread] = []

    def slow_post(body: str, subtitle: str) -> bool:
        done.wait(2)
        return True

    real_thread = threading.Thread
    monkeypatch.setattr(agent_notify, "_post", slow_post)
    monkeypatch.setattr(
        agent_notify.threading,
        "Thread",
        lambda *a, **k: threads.append(real_thread(*a, **k)) or threads[-1],
    )

    assert post_notification("Reply finished", background=True) is True
    assert not done.is_set() and threads[0].daemon is True
    done.set()
    threads[0].join(2)
    assert not threads[0].is_alive()


# ---- agent run ------------------------------------------------------------------


def test_run_finished_needs_a_terminal_stdout(
    monkeypatch: pytest.MonkeyPatch, delivered: list[tuple[str, str]], tmp_path: Path
) -> None:
    piped, terminal = io.StringIO(), _TerminalStdout(io.StringIO())
    monkeypatch.setattr(agent_notify.sys, "stdout", piped)
    assert notify_run_finished(None, workspace=str(tmp_path / "ws")) is False
    monkeypatch.setattr(agent_notify.sys, "stdout", terminal)
    assert notify_run_finished(None, workspace=str(tmp_path / "ws")) is True
    assert delivered == [("Task finished", "ws")]
    monkeypatch.chdir(tmp_path)
    assert notify_run_finished(None) is True
    assert delivered[-1][1] == tmp_path.name


def test_run_failed_reports_the_code_unless_the_person_stopped_it(
    monkeypatch: pytest.MonkeyPatch, delivered: list[tuple[str, str]]
) -> None:
    monkeypatch.setattr(agent_notify.sys, "stdout", _TerminalStdout(io.StringIO()))
    assert notify_run_finished(_error("model_auth_failed"), workspace="/w") is True
    assert notify_run_finished(_error("goal_cancelled"), workspace="/w", subject="Goal") is False
    assert notify_run_finished(None, workspace="/w", subject="Goal") is True
    assert delivered == [
        ("Task failed [model_auth_failed]", "w"),
        ("Goal finished", "w"),
    ]


# ---- agent chat -----------------------------------------------------------------


def test_chat_turn_announces_replies_and_failures_only(
    delivered: list[tuple[str, str]],
) -> None:
    assert notify_chat_turn("finished", workspace="/w") is True
    assert notify_chat_turn("failed", error=_error("model_rate_limited"), workspace="/w") is True
    assert notify_chat_turn("cancelled", workspace="/w") is False
    assert notify_chat_turn("failed", workspace="/w") is True
    assert delivered == [
        ("Reply finished", "w"),
        ("Turn failed [model_rate_limited]", "w"),
        ("Turn failed", "w"),
    ]


def test_chat_goal_announces_the_states_that_stop_on_their_own(
    delivered: list[tuple[str, str]],
) -> None:
    for status in ("working", "verifying"):
        assert notify_chat_goal(status, workspace="/w") is False
    for status in ("achieved", "failed", "paused"):
        assert notify_chat_goal(status, workspace="/w") is True
    assert [body for body, _ in delivered] == [
        "Goal achieved",
        "Goal failed",
        "Goal paused",
    ]
    assert all(subtitle == "w" for _, subtitle in delivered)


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
    assert posted == [("Task finished", "ws")]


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
    assert posted == [("Task failed [model_auth_failed]", "ws")]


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
    assert posted == [("Goal finished", "ws")]
