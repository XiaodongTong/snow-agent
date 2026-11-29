"""TUI usage observability: status badge, alert classes and /usage detail."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from textual.widgets import Static

from _agent_tui_harness import (
    FakeTuiSession,
    make_app,
    make_entries,
    press_enter_and_finish,
    transcript_lines,
    type_text,
)
from snow_agent.core.agent_loop import ContextUsageSnapshot, TurnFinished, UsageUpdated
from snow_agent.core.agent_usage import TokenUsage


def _snapshot(
    *,
    input_tokens: int | None = 12000,
    output_tokens: int | None = 6200,
    total_tokens: int | None = 18200,
    context_tokens: int | None = 12400,
    context_window: int | None = 128000,
    context_ratio: float | None = 12400 / 128000,
    context_source: str = "provider",
    session_requests: int = 2,
    provider_reported: bool = True,
) -> ContextUsageSnapshot:
    return ContextUsageSnapshot(
        last_request=TokenUsage(input_tokens=1000, output_tokens=500),
        turn_usage=TokenUsage(input_tokens=input_tokens, output_tokens=output_tokens),
        session_usage=TokenUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            provider_reported=provider_reported,
        ),
        turn_requests=1,
        session_requests=session_requests,
        session_turns=1,
        context_tokens=context_tokens,
        context_window=context_window,
        context_ratio=context_ratio,
        context_source=context_source,
    )


def _status_model(app: Any) -> str:
    return str(app.query_one("#status-model", Static).content)


def test_usage_events_feed_the_status_badge(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    snapshot = _snapshot()
    session = FakeTuiSession(first, [[UsageUpdated(snapshot), TurnFinished("done", ())]])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(100, 28)) as pilot:
            await pilot.pause()
            assert "ctx" not in _status_model(app)  # nothing before any request
            await type_text(pilot, "hello")
            await press_enter_and_finish(app, pilot)
            badge = _status_model(app)
            assert "ctx 12.4k/128k (10%)" in badge
            assert "tok 18.2k" in badge
            assert app._chat.usage_snapshot == snapshot

    asyncio.run(scenario())


def test_status_badge_switches_alert_classes_at_thresholds(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(100, 28)) as pilot:
            await pilot.pause()
            widget = app.query_one("#status-model", Static)

            def classes() -> tuple[bool, bool]:
                return ("ctx-warn" in widget.classes, "ctx-critical" in widget.classes)

            app._chat.usage_snapshot = _snapshot()
            app._update_status_model()
            assert classes() == (False, False)

            app._chat.usage_snapshot = _snapshot(
                context_ratio=0.83, context_tokens=106000
            )
            app._update_status_model()
            assert classes() == (True, False)

            app._chat.usage_snapshot = _snapshot(
                context_ratio=0.96, context_tokens=123000
            )
            app._update_status_model()
            assert classes() == (False, True)

    asyncio.run(scenario())


def test_usage_command_prints_detail(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(100, 28)) as pilot:
            await pilot.pause()
            app._chat.usage_snapshot = _snapshot()
            app.execute_command("/usage")
            await pilot.pause()
            joined = "\n".join(transcript_lines(app))
            assert "model: gpt-6-luna" in joined
            assert "provider openai" in joined
            assert "context window: 128,000" in joined
            assert "source: provider" in joined
            assert "session total:" in joined
            # A missing provider report adds the estimate note.
            app._chat.usage_snapshot = _snapshot(
                context_source="estimated",
                context_ratio=None,
                session_requests=1,
                total_tokens=4200,
                input_tokens=4200,
                output_tokens=0,
                provider_reported=False,
            )
            app.execute_command("/usage")
            await pilot.pause()
            joined = "\n".join(transcript_lines(app))
            assert "provider did not report streaming usage" in joined

    asyncio.run(scenario())


def test_usage_updated_never_prints_into_transcript(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    snapshot = _snapshot()
    session = FakeTuiSession(first, [[UsageUpdated(snapshot), TurnFinished("done", ())]])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(100, 28)) as pilot:
            await pilot.pause()
            await type_text(pilot, "hello")
            await press_enter_and_finish(app, pilot)
            lines = transcript_lines(app)
            assert not any("ctx 12.4k" in line for line in lines)
            assert not any("UsageUpdated" in line for line in lines)
            assert any("done" in line for line in lines)

    asyncio.run(scenario())


def test_clear_context_resets_usage_snapshot(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(100, 28)) as pilot:
            await pilot.pause()
            app._chat.usage_snapshot = _snapshot()
            app._update_status_model()
            assert "ctx" in _status_model(app)
            app.execute_command("/clear")
            await pilot.pause()
            assert app._chat.usage_snapshot is None
            assert "ctx" not in _status_model(app)

    asyncio.run(scenario())


def test_switch_model_refreshes_snapshot_for_new_window(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(100, 28)) as pilot:
            await pilot.pause()
            app._chat.usage_snapshot = _snapshot()
            # The fake session gains a usage_snapshot attribute, mirroring
            # the real AgentSession whose tracker re-resolved the window.
            session.usage_snapshot = _snapshot(
                context_window=64000, context_ratio=12400 / 64000
            )
            assert app._chat.switch_model(second, None) is True
            # The model picker refreshes the status row after switching.
            app._update_status_model()
            await pilot.pause()
            assert app._chat.usage_snapshot.context_window == 64000
            assert "ctx 12.4k/64k (19%)" in _status_model(app)

    asyncio.run(scenario())
