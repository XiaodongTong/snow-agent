"""Mermaid in streamed replies, submitted plans and resumed TUI sessions."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from rich.cells import cell_len
from rich.text import Text

from _agent_tui_harness import FakeTuiSession, make_app, make_entries, wait_until
from _platform_checks import assert_private
from snow_agent.core.agent_events import TextDelta, TurnFinished
from snow_agent.core.agent_session_store import ReplayTurn
from snow_agent.core.model_messages import NeutralMessage, TextPart, ToolCallPart
from snow_agent.entrypoints.agent_tui.diagrams import preview_uri
from snow_agent.entrypoints.agent_tui.history_replay import build_history_blocks
from snow_agent.entrypoints.agent_tui.palette import default_transcript_palette
from snow_agent.entrypoints.agent_tui.transcript import TranscriptWriter

SOURCE = "flowchart LR\n  A[请求] --> B[回复]"
REPLY = f"Before\n\n```mermaid\n{SOURCE}\n```\n\nAfter"


def test_stream_waits_for_close_and_only_replaces_fence(snow_config: Path) -> None:
    chunks: list[str] = []
    writer = TranscriptWriter(chunks.append, width=500)
    for fragment in ("Before\n\n``", "`mer", "maid\n", SOURCE, "\n``"):
        writer._show_event(TextDelta(fragment))
    assert "".join(chunks) == "Before\n"
    assert not (snow_config / "diagrams").exists()
    writer._show_event(TurnFinished(REPLY, ()))
    page, = (snow_config / "diagrams").glob("*.html")
    assert "".join(chunks).splitlines() == [
        "Before", "", "❄  Mermaid ↗", page.as_uri(), "", "After"
    ]
    assert "A[请求] --&gt; B[回复]" in page.read_text()


def test_private_shared_assets_repair_and_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "私人 cache#1"
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(base))
    bad = "</code></pre><script>alert(1)</script>&"
    uri = preview_uri(bad)
    root = base / "diagrams"
    page, = root.glob("*.html")
    assert uri == page.as_uri() and "%20" in uri and "%23" in uri
    html = page.read_text()
    assert bad not in html and "&lt;script&gt;alert(1)&lt;/script&gt;&amp;" in html
    assert "default-src 'none'" in html
    assert "https://" not in html
    engine = root / "assets" / "mermaid.min.js"
    original = engine.read_bytes()
    assert b"mermaid" in original
    for item in (root, page, engine):
        assert_private(item, 0o700 if item.is_dir() else 0o600)
    before = (page.stat().st_mtime_ns, engine.stat().st_mtime_ns)
    assert preview_uri(bad) == uri
    assert preview_uri(SOURCE) != uri
    assert before == (page.stat().st_mtime_ns, engine.stat().st_mtime_ns)
    assert len(list(root.glob("*.html"))) == 2
    engine.write_bytes(b"broken")
    page.unlink()
    assert preview_uri(bad) == uri and page.read_text() == html
    assert engine.read_bytes() == original


def test_no_preview_for_incomplete_or_nested_examples_and_write_failure(snow_config: Path) -> None:
    chunks: list[str] = []
    writer = TranscriptWriter(chunks.append)
    for reply in ("~~~~mermaid\n" + SOURCE + "\n~~~", "````markdown\n" + REPLY + "\n````"):
        writer.begin_turn("show")
        writer._show_event(TurnFinished(reply, ()))
    assert not (snow_config / "diagrams").exists()
    snow_config.mkdir(exist_ok=True)
    (snow_config / "diagrams").write_text("occupied")
    writer.begin_turn("show")
    writer._show_event(TurnFinished(REPLY, ()))
    text = "".join(chunks)
    assert text.count("flowchart LR") == 3 and "file:" not in text


def test_replay_restores_plan_and_final_answer_links_and_details(snow_config: Path) -> None:
    plan = "~~~Mermaid\nsequenceDiagram\nA->>B: hello\n~~~"
    turn = ReplayTurn(
        (
            NeutralMessage("assistant", (ToolCallPart("p", "SubmitPlan", {"plan": plan}, ""),)),
            NeutralMessage("assistant", (TextPart(REPLY),)),
        ), (), "saved transcript",
    )
    blocks = build_history_blocks([turn], width=42, palette=default_transcript_palette())
    assert len(list((snow_config / "diagrams").glob("*.html"))) == 2
    diagrams = [b for b in blocks if "Mermaid ↗" in b.commit(42)]
    assert len(diagrams) == 2
    for block, source in zip(diagrams, ("sequenceDiagram", "flowchart LR"), strict=True):
        assert block.expandable and source not in block.commit(42)
        assert all(cell_len(row) <= 41 for row in block.lines(42))
        block.set_expanded(True, 42)
        assert source in block.commit(42)


def test_styled_preview_keeps_plain_address_when_replaying_saved_ansi(snow_config: Path) -> None:
    chunks: list[str] = []
    writer = TranscriptWriter(chunks.append, palette=default_transcript_palette(), width=500)
    writer.final_only = True
    writer._show_event(TextDelta(REPLY))
    assert not chunks
    writer._show_event(TurnFinished(REPLY, ()))
    page, = (snow_config / "diagrams").glob("*.html")
    styled = "".join(chunks)
    assert "\x1b]8;" in styled
    assert Text.from_ansi(styled).plain.count(page.as_uri()) == 1
    chunks.clear()
    writer.replay_session("test", [ReplayTurn((), (), styled)], total_turns=1, model_id="m")
    restored = "".join(chunks)
    assert restored.count(page.as_uri()) == 1 and "]8;" not in restored


def test_ctrl_o_toggles_only_source_in_chat(tmp_path: Path, snow_config: Path) -> None:
    first, second = make_entries(tmp_path)
    session = FakeTuiSession(first, [[TextDelta(REPLY), TurnFinished(REPLY, ())]])
    app = make_app(tmp_path, {first.id: session}, first, second)

    async def scenario() -> None:
        async with app.run_test(size=(130, 32)) as pilot:
            app._writer.visual_thinking = True
            app._input.text = "show"
            await pilot.press("enter")
            await wait_until(lambda: not app.turn_running, pilot)
            for step, opened in enumerate((False, True, False)):
                if step:
                    await pilot.press("ctrl+o")
                await pilot.pause()
                text = "\n".join(
                    line for block in app._turn_tail.history_blocks for line in block.lines(130)
                )
                assert text.count("Mermaid ↗") == 1 and text.count("file:///") == 1
                assert ("flowchart LR" in text) == opened

    asyncio.run(scenario())
