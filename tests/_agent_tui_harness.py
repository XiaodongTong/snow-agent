"""Drive the real Textual App with pilot and a scripted AgentSession.

Scenarios use asyncio.run so the component suite needs no asyncio plugin.
"""

from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path
from typing import Any

import yaml
from textual.widgets import OptionList, TextArea

from snow_agent.core.agent_loop import SteerInjected
from snow_agent.core.agent_models import ModelEntry
from snow_agent.core.agent_tools import WorkspaceTools
from snow_agent.entrypoints import tui

#: SGR style runs emitted by the transcript palette; stripped for assertions.
_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")


class WaitCancel:
    """Script step that blocks the fake turn until session.cancel()."""



class DrainSteer:
    """Script step that mimics the loop's safe step boundary.

    Consumes every pending steer from the bound inbox and yields one
    ``SteerInjected`` event; queue items stay pending like in the real loop.
    With ``wait=True`` it first polls for a pending steer (bounded), so
    multi-keystroke pilot typing does not race the scripted boundary.
    """

    def __init__(self, *, wait: bool = False, timeout: float = 8.0) -> None:
        self.wait = wait
        self.timeout = timeout



class FakeTuiSession:
    """Scripted AgentSession stand-in; each entry of ``turns`` is one turn."""

    def __init__(self, entry: ModelEntry, turns: list[list[Any]]) -> None:
        self.entry = entry
        self.thinking: Any = None
        self.turns = [list(turn) for turn in turns]
        self.turn_texts: list[str] = []
        self.cancel_requested = False
        self._cancel_event = asyncio.Event()
        self.running = False
        self.inbox: Any = None  # bound by ChatSession.bind_inbox when shared

    def switch_model(self, entry: ModelEntry, *, thinking: Any = None) -> None:
        self.entry = entry
        self.thinking = thinking

    def bind_inbox(self, inbox: Any) -> None:
        self.inbox = inbox

    async def run_turn(self, user_text: str, api_key: str) -> Any:
        self.running = True
        try:
            self.turn_texts.append(user_text)
            script = self.turns.pop(0)
            for step in script:
                if isinstance(step, WaitCancel):
                    await self._cancel_event.wait()
                    continue
                if isinstance(step, asyncio.Event):
                    await step.wait()
                    continue
                if isinstance(step, DrainSteer):
                    if step.wait:
                        deadline = asyncio.get_event_loop().time() + step.timeout
                        while not (self.inbox is not None and self.inbox.has_steers):
                            if asyncio.get_event_loop().time() > deadline:
                                break
                            await asyncio.sleep(0.05)
                    steers = self.inbox.drain_steers() if self.inbox is not None else ()
                    if steers:
                        yield SteerInjected(items=steers)
                    continue
                yield step
        finally:
            self.running = False

    def cancel(self) -> None:
        self.cancel_requested = True
        self._cancel_event.set()



def make_entries(tmp_path: Path) -> tuple[ModelEntry, ModelEntry]:
    """Two model entries sharing one fake key file."""
    key = tmp_path / "k.env"
    key.write_text("fake-tui-key\n", encoding="utf-8")
    first = ModelEntry(
        id="gpt-6-luna",
        provider="openai",
        protocol="openai",
        base_url="https://api.example.com/v1",
        model="gpt-6-luna",
        api_key_path=key,
    )
    second = ModelEntry(
        id="MiniMax-M3.1-flash",
        provider="minimax",
        protocol="anthropic",
        base_url="https://api.minimaxi.com/anthropic",
        model="MiniMax-M3.1-flash",
        api_key_path=key,
    )
    return first, second



def isolated_models_path(tmp_path: Path, *entries: ModelEntry) -> Path:
    """A models.yaml that contains exactly ``entries``, beside their key file."""
    models: list[dict[str, Any]] = []
    for entry in entries:
        item: dict[str, Any] = {
            "id": entry.id,
            "provider": entry.provider,
            "protocol": entry.protocol,
            "base_url": entry.base_url,
            "model": entry.model,
            "api_key_file": entry.api_key_path.name,
        }
        if entry.reasoning_options:
            item["reasoning"] = True
            item["reasoning_options"] = [dict(option) for option in entry.reasoning_options]
        elif entry.reasoning:
            item["reasoning"] = True
        models.append(item)
    path = tmp_path / "models.yaml"
    path.write_text(
        yaml.safe_dump({"models": models}, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    return path


def make_app(
    tmp_path: Path,
    sessions: dict[str, FakeTuiSession],
    first: ModelEntry,
    second: ModelEntry,
    *,
    reviewer_factory: Any = None,
) -> Any:
    """The real TUI App with the fake session factory injected.

    ``reviewer_factory`` optionally provides the goal reviewer sessions
    (signature ``(entry, tools) -> session``); without it the goal loop
    builds real reviewer sessions. Every session the factory hands out is
    recorded on the app as ``created_sessions`` (hand-out order), so tests
    hold the session objects themselves.
    """
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)

    def factory(entry: ModelEntry, tools: Any, thinking: Any = None) -> Any:
        session = sessions[entry.id]
        created.append(session)
        return session

    created: list[Any] = []
    app = tui.AgentTuiApp(
        entries=(first, second),
        entry=first,
        tools=WorkspaceTools(workspace),
        workspace=workspace,
        session_factory=factory,
        reviewer_factory=reviewer_factory,
        config_path=isolated_models_path(tmp_path, first, second),
    )
    app.created_sessions = created
    return app



async def wait_until(predicate: Any, pilot: Any, timeout: float = 5.0) -> None:
    """Spin the app loop until ``predicate`` holds or the timeout hits."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await pilot.pause()
    raise AssertionError("condition not met before timeout")



def assert_inline_card(app: Any) -> None:
    card = app.screen.query_one(".inline-card")
    assert 0 < card.region.width < app.size.width
    assert card.region.bottom <= app.size.height
    assert all(side[0] == "round" for side in card.styles.border)
    assert card.styles.background.a == 0


def static_texts(app: Any, selector: str) -> list[str]:
    return [str(widget.content) for widget in app.query(selector)]



def transcript(app: Any) -> str:
    """The session transcript with SGR styling stripped, for assertions."""
    return _SGR_RE.sub("", app.transcript_text)


def transcript_lines(app: Any) -> list[str]:
    """Non-empty transcript lines, in print order (rstripped: styled lines
    can carry rich's own block padding inside the SGR run)."""
    return [line.rstrip() for line in transcript(app).split("\n") if line.strip()]


def banner_count(app: Any) -> int:
    """How many times the banner printed: once per first screen."""
    from snow_agent import __version__

    title = f"snow-agent {__version__}"
    return sum(title in line for line in transcript_lines(app))


def last_screen(app: Any) -> str:
    """The transcript from the last banner on: the current first screen."""
    from snow_agent import __version__

    return transcript(app).rsplit(f"snow-agent {__version__}", 1)[-1]



async def type_text(pilot: Any, text: str) -> None:
    """Send each character as a key and wait for the screen after the draft."""
    await pilot.press(*text)



def screen_query(app: Any, selector: str) -> Any:
    """Query the active screen only: modal pickers live outside App.query."""
    return app.screen.query(selector)



async def press_enter_and_finish(app: Any, pilot: Any) -> None:
    await pilot.press("enter")
    await wait_until(lambda: not app.turn_running, pilot)



def make_grouped_entries(tmp_path: Path) -> tuple[ModelEntry, ModelEntry]:
    """One flat entry plus one provider entry carrying reasoning options."""
    key = tmp_path / "k.env"
    key.write_text("fake-tui-key\n", encoding="utf-8")
    flat = ModelEntry(
        id="gpt-6-luna",
        provider="openai",
        protocol="openai",
        base_url="https://api.example.com/v1",
        model="gpt-6-luna",
        api_key_path=key,
    )
    zhipu = ModelEntry(
        id="zhipu/glm-4.7",
        provider="zhipu",
        protocol="openai",
        base_url="https://open.bigmodel.cn/api/paas/v4",
        model="glm-4.7",
        api_key_path=key,
        provider_name="Zhipu GLM",
        reasoning=True,
        reasoning_options=({"type": "effort", "values": ["low", "high"]},),
    )
    return flat, zhipu



def make_grouped_app(
    tmp_path: Path, sessions: dict[str, FakeTuiSession], first: ModelEntry, second: ModelEntry
) -> Any:
    """Like :func:`make_app`; hand-outs recorded on ``app.created_sessions``."""
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)

    def factory(entry: ModelEntry, tools: Any, thinking: Any = None) -> Any:
        session = sessions[entry.id]
        created.append(session)
        return session

    created: list[Any] = []
    app = tui.AgentTuiApp(
        entries=(first, second),
        entry=first,
        tools=WorkspaceTools(workspace),
        workspace=workspace,
        session_factory=factory,
        config_path=isolated_models_path(tmp_path, first, second),
    )
    app.created_sessions = created
    return app



async def focus_and_enter(pilot: Any, option_list: Any) -> None:
    """Wait until the option list holds focus, then press enter."""
    await wait_until(lambda: option_list.has_focus, pilot)
    await pilot.press("enter")



async def pick_highlighted(pilot: Any, option_list: Any) -> None:
    """Confirm the highlighted option directly via enter.

    Picker screens keep focus in the search input while up/down move the
    highlight; enter confirms whatever is highlighted without changing focus.
    """
    del option_list
    await pilot.press("enter")



async def open_model_picker(pilot: Any, app: Any) -> Any:
    app.query_one("#input", TextArea).text = "/model"
    await pilot.press("enter")
    await wait_until(lambda: bool(screen_query(app, "#model-picker-options")), pilot)
    return app.screen.query_one("#model-picker-options", OptionList)

