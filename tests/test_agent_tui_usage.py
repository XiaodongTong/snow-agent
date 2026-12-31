"""TUI usage observability: status badge, alert classes and /usage detail."""

from __future__ import annotations

import asyncio
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from rich.cells import cell_len
from textual.widgets import Static

from _agent_tui_harness import (
    FakeTuiSession,
    make_app,
    make_entries,
    press_enter_and_finish,
    transcript_lines,
    type_text,
    wait_until,
)
from snow_agent.core.agent_loop import ContextUsageSnapshot, TurnFinished, UsageUpdated
from snow_agent.core.agent_models import ThinkingChoice
from snow_agent.core.agent_usage import TokenUsage
from snow_agent.entrypoints.agent_tui.palette import SNOW_COLORS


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
            assert "ctx ▱▱▱▱▱ 12.4k/128k" in badge
            assert "tok 18.2k" in badge
            assert app._chat.usage_snapshot == snapshot

    asyncio.run(scenario())


def test_context_meter_colors_only_usage_at_warning_thresholds(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    app = make_app(tmp_path, {first.id: FakeTuiSession(first, [])}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(100, 28)) as pilot:
            await pilot.pause()
            widget = app.query_one("#status-model", Static)
            for ratio, color in (
                (0.799, "secondary"),
                (0.80, "warning"),
                (0.949, "warning"),
                (0.95, "error"),
            ):
                app._chat.usage_snapshot = _snapshot(context_ratio=ratio, context_source="estimated")
                app._update_status_model()
                content = widget.content
                # The text is used/window (``~`` marks an estimate); only the label and the
                # filled meter take the threshold colour, the numbers stay in the base style.
                assert "~12.4k/128k" in content.plain
                assert any(
                    str(span.style) == SNOW_COLORS[color]
                    and content.plain[span.start:span.end].startswith("ctx ")
                    for span in content.spans
                )
                assert str(content.style) == SNOW_COLORS["tool"]

    asyncio.run(scenario())


def test_status_layout_at_68_columns_preserves_branch_and_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path.resolve()))
    first, second = make_entries(tmp_path)
    first = replace(first, id="provider/very-long-model-name-with-宽字符")
    app = make_app(tmp_path, {first.id: FakeTuiSession(first, [])}, first, second)
    repo = app.workspace_path
    subprocess.run(["git", "init", "-q", "-b", "feature/sidebar", str(repo)], check=True)

    async def scenario() -> None:
        async with app.run_test(size=(120, 24)) as pilot:
            workspace = app.query_one("#workspace", Static)
            metadata = app.query_one("#status-model", Static)
            app._chat.thinking = ThinkingChoice("thinking: high", "effort", effort="high")
            app._chat.usage_snapshot = _snapshot(context_ratio=0.95)
            app._writer.final_only = True
            app._writer.tool_detail = True
            app._update_status_model()
            for width in (120, 80, 68):
                await pilot.resize_terminal(width, 24)
                await wait_until(lambda: "(feature/sidebar)" in str(workspace.content), pilot)
                await pilot.pause()
                assert str(workspace.content) == "~/ws (feature/sidebar)"
                assert workspace.region.height == metadata.region.height == 1
                assert workspace.region.right <= metadata.region.x < width
                assert metadata.region.right <= width
                assert cell_len(str(metadata.content)) <= metadata.region.width
                # the occupancy text and the intensity stay whole on every width
                assert "12.4k/128k" in str(metadata.content)
                assert "· high" in str(metadata.content)
                if width == 120:  # only the model name gives way, the totals stay
                    assert "very-long-model-name" in str(metadata.content)
                    assert "tok 18.2k" in str(metadata.content)
                    assert "final-only" in str(metadata.content) and "tool-detail" in str(metadata.content)
                if width == 80:  # the views shorten before the meter gives way
                    assert "final" in str(metadata.content) and "detail" in str(metadata.content)
                if width >= 80:
                    assert "▰" in str(metadata.content)
            subprocess.run(
                ["git", "-C", str(repo), "symbolic-ref", "HEAD", "refs/heads/feature/updated"],
                check=True,
            )
            await wait_until(lambda: "(feature/updated)" in str(workspace.content), pilot)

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
            assert "Token usage" in joined
            assert "Model           gpt-6-luna" in joined
            assert "Provider        openai" in joined
            assert "Protocol        openai" in joined
            assert "Context window  128,000" in joined
            assert "12,400 tokens · ▰▱▱▱▱▱▱▱▱▱▱▱ 9.7% · Provider" in joined
            assert "Session total   12,000 in" in joined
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
            assert not any("ctx " in line or "tok 18.2k" in line for line in lines)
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
            assert "ctx ▰▱▱▱▱ 12.4k/64k" in _status_model(app)

    asyncio.run(scenario())


def test_unknown_window_keeps_context_badge_without_meter(tmp_path: Path) -> None:
    first, second = make_entries(tmp_path)
    app = make_app(tmp_path, {first.id: FakeTuiSession(first, [])}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(100, 28)) as pilot:
            await pilot.pause()
            app._chat.usage_snapshot = _snapshot(context_window=None, context_ratio=None)
            app._update_status_model()
            # An unknown window is stated, not hidden: no meter (an empty bar would
            # read as 0% used), the used tokens stay and the totals still fit.
            badge = _status_model(app)
            assert "ctx 12.4k/?" in badge
            assert "▰" not in badge and "▱" not in badge
            assert "tok 18.2k" in badge
            # Narrow rows drop the totals first; the context badge is the last to go.
            await pilot.resize_terminal(40, 24)
            await pilot.pause()
            badge = _status_model(app)
            assert "ctx 12.4k/?" in badge
            assert "tok" not in badge

    asyncio.run(scenario())
