"""TranscriptWriter: turn events rendered as append-only transcript chunks."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any

import pytest
from rich.cells import cell_len
from rich.style import Style

from snow_agent.core.agent_goal import (
    CheckOutcome,
    GoalBudget,
    GoalCriteria,
    GoalSnapshot,
    ReviewVerdict,
)
from snow_agent.core.agent_loop import (
    SteerInjected,
    TextDelta,
    ThinkingDelta,
    ToolCallFinished,
    ToolCallStarted,
    TurnCancelled,
    TurnEvent,
    TurnFailed,
    TurnFinished,
)
from snow_agent.core.agent_tools import FileChange
from snow_agent.entrypoints.agent_tui.markdown_render import page_width
from snow_agent.entrypoints.agent_tui.transcript import (
    TOOL_DETAIL_DISPLAY_BYTES,
    TOOL_RESULT_DISPLAY_BYTES,
    TranscriptPalette,
    TranscriptWriter,
)
from snow_agent.entrypoints.agent_tui.turn_tail import _Text


@pytest.fixture(autouse=True)
def _color_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep ANSI assertions independent of the parent terminal's settings."""
    monkeypatch.delenv("NO_COLOR", raising=False)


class Recorder:
    """Emit callable that asserts the whole-lines-only chunk contract."""

    def __init__(self) -> None:
        self.chunks: list[str] = []

    def __call__(self, chunk: str) -> None:
        assert chunk.endswith("\n"), f"chunk not newline-terminated: {chunk!r}"
        assert "\r" not in chunk
        self.chunks.append(chunk)

    @property
    def text(self) -> str:
        return "".join(self.chunks)

    @property
    def lines(self) -> list[str]:
        return self.text.split("\n")[:-1]


def make_writer(width: int = 40, palette: TranscriptPalette | None = None, **attrs: Any) -> tuple[
    TranscriptWriter, Recorder
]:
    recorder = Recorder()
    writer = TranscriptWriter(recorder, width=width, palette=palette)
    for name, value in attrs.items():
        setattr(writer, name, value)
    return writer, recorder


def feed(writer: TranscriptWriter, *events: TurnEvent) -> None:
    """Drive events through the real async ``show_event`` API."""

    async def run() -> None:
        for event in events:
            await writer.show_event(event)

    asyncio.run(run())


def strip_sgr(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def test_replay_joins_output_limited_fragments_once():
    from snow_agent.core.agent_session_store import ReplayTurn
    from snow_agent.core.model_messages import NeutralMessage, TextPart

    writer, recorder = make_writer()
    turn = ReplayTurn((
        NeutralMessage("user", (TextPart("question"),)),
        NeutralMessage("assistant", (TextPart("first line\nsecond "),)),
        NeutralMessage("assistant", (TextPart("line"),)),
    ), (), None)
    writer.replay_session("id", [turn], total_turns=1, model_id="model")
    output = strip_sgr(recorder.text)
    assert output.count("first line") == output.count("second line") == 1


def run_scenario(writer: TranscriptWriter) -> None:
    """One representative transcript: banner, turn, tools, answer, outcome."""
    writer.banner("snow-agent 0.2.18", "test")
    writer.begin_turn("fix the bug")
    feed(writer, ThinkingDelta("plan\n"))
    feed(
        writer,
        TextDelta("# Result\n\ndraft narration\n"),
        ToolCallStarted(name="Glob", call_id="c1"),
        ToolCallFinished(name="Glob", call_id="c1", ok=True),
        TextDelta("done with `code`\n"),
        TurnFinished("done with `code`\n", (FileChange("a.py", "created"),)),
    )
    feed(writer, TurnFailed("model_auth_failed", "rejected", ("retry",), ()))
    writer.post_line("queued", "note")
    writer.divider("section")


# ---- banner and user blocks -----------------------------------------------------


def test_banner_is_one_chunk_without_leading_blank() -> None:
    writer, rec = make_writer(width=40)
    writer.banner("snow-agent 0.2.18", "gpt-6 · provider")
    assert rec.chunks == ["❄ snow-agent 0.2.18\n  gpt-6 · provider\n"]


def test_wide_banner_renders_nordic_starflake_logo_and_metadata() -> None:
    from snow_agent.entrypoints.agent_tui.brand import (
        LOGO_HEIGHT,
        LOGO_WIDTH,
        SNOWFLAKE_PIXELS,
        render_setup_header,
        render_snowflake_logo,
    )
    from snow_agent.entrypoints.agent_tui.palette import default_transcript_palette

    # Bitmap is 12x13 (6x13 half-block cells) and both horizontally and vertically symmetric.
    assert len(SNOWFLAKE_PIXELS) == LOGO_HEIGHT * 2 == 12
    assert all(len(row) == LOGO_WIDTH == 13 for row in SNOWFLAKE_PIXELS)
    assert all(row == row[::-1] for row in SNOWFLAKE_PIXELS)
    assert list(SNOWFLAKE_PIXELS) == list(reversed(SNOWFLAKE_PIXELS))

    # Plain monochrome logo has exact 6x13 cells and zero ANSI styles.
    plain_logo = render_snowflake_logo(styled=False)
    assert len(plain_logo) == LOGO_HEIGHT
    assert all(row.cell_len == LOGO_WIDTH and not row.spans for row in plain_logo)

    # Styled logo uses saturated colors readable on white/light backgrounds (no near-white pixels).
    styled_logo = render_snowflake_logo(styled=True)
    for row in styled_logo:
        for span in row.spans:
            for color in (span.style.color, span.style.bgcolor):
                if color is not None and color.triplet is not None:
                    r, g, b = color.triplet
                    assert min(r, g, b) < 200, f"logo color too pale on white background: {color}"

    # Wide styled banner emits one chunk, 6 rows, with RGB frost colors and metadata.
    writer, rec = make_writer(width=80, palette=default_transcript_palette())
    writer.banner(
        "snow-agent 0.4.0",
        "MiniMax-M3.1-Flash · medium",
        workspace="~/workingspace/snow-agent",
        branch="main",
    )
    assert len(rec.chunks) == 1
    raw = rec.chunks[0]
    assert "\x1b[38;2;" in raw
    lines = strip_sgr(raw).splitlines()
    assert len(lines) == 6
    title_start = lines[1].index("snow-agent 0.4.0")
    assert lines[2].index("─") == title_start
    assert lines[2][title_start:] == "─" * cell_len(lines[1][title_start:])
    assert "MiniMax-M3.1-Flash · medium" in lines[3]
    assert "~/workingspace/snow-agent (main)" in lines[4]
    assert all(cell_len(line) <= 80 for line in lines)

    # Long workspace clips cleanly on one line without breaking logo alignment.
    writer2, rec2 = make_writer(width=48)
    writer2.banner(
        "snow-agent 0.4.0",
        "very-long-model-identifier · medium",
        workspace="/a/very/long/workspace/path/project-alpha",
        branch="feature/nordic-snowflake-branding",
    )
    narrow_lines = rec2.text.splitlines()
    assert len(narrow_lines) == 6
    assert all(cell_len(line) <= 48 for line in narrow_lines)
    assert "medium" in narrow_lines[3]

    # Setup header adapts to short/narrow terminals without losing its title.
    tall = render_setup_header("Snow Agent setup", "snow-agent 0.4.0", width=72, height=26)
    assert len(tall.plain.splitlines()) == 6 and "Snow Agent setup" in tall.plain
    short = render_setup_header("Snow Agent setup", "snow-agent 0.4.0", width=56, height=18)
    assert len(short.plain.splitlines()) == 1 and "❄ Snow Agent setup" in short.plain


def test_fast_branch_and_status_metadata_styles(tmp_path: Path) -> None:
    from snow_agent.entrypoints.agent_tui.palette import SNOW_COLORS
    from snow_agent.entrypoints.agent_tui.status import fast_branch, status_metadata

    # Non-git directory returns empty string.
    assert fast_branch(tmp_path) == ""

    # Standard .git directory HEAD.
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/feat/snow\n", encoding="utf-8")
    nested = repo / "src" / "pkg"
    nested.mkdir(parents=True)
    assert fast_branch(nested) == "feat/snow"

    # Linked worktree .git file pointer.
    gitdir = tmp_path / "real-gitdir"
    gitdir.mkdir()
    (gitdir / "HEAD").write_text("ref: refs/heads/wt-branch\n", encoding="utf-8")
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
    assert fast_branch(wt) == "wt-branch"

    # status_metadata styles workspace branch and thinking intensity distinctly.
    ws_text, model_text = status_metadata(
        80,
        path="~/workingspace/snow-agent",
        branch="main",
        model="MiniMax-M3.1-Flash",
        thinking="medium",
        views=(),
        usage=None,
    )
    assert ws_text.plain == "~/workingspace/snow-agent (main)"
    assert any(span.style == SNOW_COLORS["detail"] for span in ws_text.spans)
    assert model_text.plain == "MiniMax-M3.1-Flash · medium · auto"
    assert any(span.style == SNOW_COLORS["secondary"] for span in model_text.spans)


def test_user_block_wraps_and_indents_multiline() -> None:
    writer, rec = make_writer(width=30)
    writer.begin_turn("first message\nsecond line")
    assert rec.lines == ["❯ first message", "  second line"]
    rec.chunks.clear()
    writer.begin_turn("word " * 12)
    assert len(rec.chunks) == 1
    rows = [row for row in rec.lines if row.strip()]
    assert rows[0].startswith("❯ ")
    assert all(row.startswith("  ") for row in rows[1:])
    assert all(cell_len(row) <= 30 for row in rows)
    assert " ".join(rows).replace("❯", "").split() == ["word"] * 12


def test_user_block_wraps_cjk_by_cell_width() -> None:
    writer, rec = make_writer(width=12)
    writer.begin_turn("一二三四五六七八九十甲乙")
    assert rec.lines == ["❯ 一二三四五", "  六七八九十", "  甲乙"]
    assert all(cell_len(row) <= 12 for row in rec.lines)


# ---- blank-line policy ------------------------------------------------------------


def test_blank_line_policy_between_block_kinds() -> None:
    writer, rec = make_writer(width=40)
    writer.banner("t", "model")
    writer.begin_turn("hello")
    feed(writer, ThinkingDelta("plan\n"))
    feed(writer, TextDelta("answer\n"))
    feed(
        writer,
        ToolCallStarted(name="Glob", call_id="c1"),
        ToolCallFinished(name="Glob", call_id="c1", ok=True),
    )
    feed(writer, TextDelta("more\n"), TurnFinished("more\n", ()))
    assert rec.lines == [
        "❄ t",
        "  model",
        "",
        "❯ hello",
        "",
        "▸ thinking  plan",
        "",
        "answer",
        "",
        "✓ Glob · ok",
        "",
        "more",
    ]
    assert not rec.text.startswith("\n")
    assert "\n\n\n" not in rec.text


def test_begin_turn_separates_turns_with_one_blank() -> None:
    writer, rec = make_writer(width=40)
    writer.begin_turn("one")
    feed(writer, TurnFinished("reply", ()))
    writer.begin_turn("two")
    assert rec.lines == ["❯ one", "", "reply", "", "❯ two"]
    assert len(rec.chunks) == 3
    assert rec.chunks[2] == "\n❯ two\n"


# ---- thinking ------------------------------------------------------------------


def test_thinking_commits_one_summary_line_when_the_segment_closes() -> None:
    """Streaming stays off the scrollback; close writes one labeled line in order."""
    writer, rec = make_writer(width=20)
    seen: list[tuple[str, str]] = []
    writer.on_thinking = lambda kind, text: seen.append((kind, text))
    feed(writer, ThinkingDelta("step one\nstep two\n"))
    assert rec.lines == []
    assert seen == [("delta", "step one\nstep two\n")]
    feed(writer, TextDelta("answer\n"))
    thinking = next(line for line in rec.lines if line.startswith("▸ thinking"))
    assert "step two" in thinking
    assert "step one" not in thinking
    feed(writer, ThinkingDelta("思" * 30))
    assert any(line.strip() == "answer" for line in rec.lines)
    assert rec.lines.index(thinking) < next(
        i for i, line in enumerate(rec.lines) if line.strip() == "answer"
    )
    writer.finish_turn()
    summary = next(line for line in rec.lines if "思" in line)
    assert summary.startswith("▸ thinking")
    assert "\n" not in summary
    assert cell_len(summary) <= 20
    assert summary.endswith("…")


def test_thinking_dropped_when_final_only() -> None:
    writer, rec = make_writer(width=40, final_only=True)
    feed(writer, ThinkingDelta("secret plan\nmore\n"))
    assert rec.chunks == []


def test_visual_thinking_row_separates_like_a_composed_block() -> None:
    """The page row's separator blank follows the composed-block rules.

    The writer keeps its bookkeeping as if the thinking block was written, so
    the row the page prints later opens with the same blank a printed block
    would have had - and adjacent segments do not double it.
    """
    writer, rec = make_writer(width=40)
    writer.visual_thinking = True
    feed(writer, ThinkingDelta("plan\n"))
    # nothing written yet: the first block never opens with a blank
    assert writer.thinking_lead_blank() is False

    writer.banner("snow-agent", "test")
    writer.begin_turn("task")
    feed(writer, ThinkingDelta("more\n"))
    # after the user block: separated like the thinking block would have been
    assert writer.thinking_lead_blank() is True

    # an answer between the segments makes the next one separated again
    feed(writer, TextDelta("answer\n"))
    feed(writer, ThinkingDelta("even more\n"))
    assert writer.thinking_lead_blank() is True

    # two adjacent segments (nothing composed between them) stay unseparated
    feed(writer, TextDelta(""))
    feed(writer, ThinkingDelta("again\n"))
    assert writer.thinking_lead_blank() is False
    # visual mode never prints the thinking rows; everything else does
    assert not any("thinking" in chunk for chunk in rec.chunks)
    assert "\nanswer\n" in rec.chunks  # the answer kept its separator blank


def test_tool_row_reaches_the_page_hook_in_both_shapes() -> None:
    """With a page hooked, a finished tool call is handed over, not printed.

    The hook gets the row alone and the row with its detail. The writer keeps
    its bookkeeping as if the row alone was written, so the next block is
    separated by one blank line, as it is after a printed tool row.
    """
    seen: list[tuple[str, str]] = []
    writer, rec = make_writer(width=40)
    writer.on_tool_row = lambda closed, opened: seen.append((closed, opened))
    feed(writer, ToolCallStarted(name="Glob", call_id="c1", arguments={"pattern": "*.md"}))
    feed(
        writer,
        ToolCallFinished(
            name="Glob",
            call_id="c1",
            ok=True,
            result={"ok": True, "data": {"paths": ["a.md"]}},
        ),
    )
    assert seen == [
        (
            "✓ Glob *.md · 1 file\n",
            "✓ Glob *.md · 1 file\n  ├─ pattern: *.md\n  │  a.md\n  ╰─ 1 file\n",
        )
    ]
    feed(writer, TextDelta("Done.\n"), TurnFinished("Done.\n", ()))
    assert rec.lines == ["", "Done."]


# ---- answer units -----------------------------------------------------------------


def test_answer_heading_unit() -> None:
    writer, rec = make_writer(width=40)
    feed(writer, TextDelta("# Big Title\n"), TurnFinished("# Big Title\n", ()))
    assert [line.strip() for line in rec.lines if line.strip()] == ["Big Title"]
    assert "#" not in rec.text


def test_answer_list_continuation_merges_into_one_unit() -> None:
    writer, rec = make_writer(width=40)
    streamed = "- item one\n  continued\n"
    feed(writer, TextDelta(streamed), TurnFinished(streamed, ()))
    assert [line.strip() for line in rec.lines if line.strip()] == ["• item one continued"]


def test_answer_setext_underline_merges() -> None:
    writer, rec = make_writer(width=40)
    streamed = "My Title\n===\n"
    feed(writer, TextDelta(streamed), TurnFinished(streamed, ()))
    assert [line.strip() for line in rec.lines if line.strip()] == ["My Title"]
    assert all("===" not in line for line in rec.lines)


def test_answer_fence_emits_at_closing_fence() -> None:
    writer, rec = make_writer(width=40)
    feed(writer, TextDelta("before\n```python\nprint(1)\n```\n"))
    assert "print(1)" in rec.text  # already out before the turn ends
    feed(writer, TurnFinished("before\n```python\nprint(1)\n```\n", ()))
    assert rec.text.count("print(1)") == 1
    assert "```" not in rec.text  # rich renders the fence without markers
    assert rec.lines.index("before") < rec.text.index("print(1)")


def test_answer_long_fence_streams_incrementally_without_reopening_header() -> None:
    writer, rec = make_writer(width=40)
    code_lines = [f"line{i} = {i}" for i in range(45)]
    feed(writer, TextDelta("```python\n" + "\n".join(code_lines[:10]) + "\n"))
    # Completed lines inside an open fence stream out immediately with one header cap
    assert len(rec.chunks) == 1
    first_rows = [line.strip() for line in rec.chunks[0].split("\n") if line.strip()]
    assert first_rows == ["╭─ python", *[f"│ {line}" for line in code_lines[:10]]]
    feed(writer, TextDelta("\n".join(code_lines[10:25]) + "\n"))
    assert len(rec.chunks) == 2
    second_rows = [line.strip() for line in rec.chunks[1].split("\n") if line.strip()]
    assert second_rows == [f"│ {line}" for line in code_lines[10:25]]
    assert not rec.chunks[1].startswith("\n")  # no blank line inside one code block
    feed(writer, TextDelta("\n".join(code_lines[25:]) + "\n```\n"))
    assert len(rec.chunks) == 3
    rest_rows = [line.strip() for line in rec.chunks[2].split("\n") if line.strip()]
    assert rest_rows == [*[f"│ {line}" for line in code_lines[25:]], "╰─"]


def test_answer_table_buffered_and_emitted_together() -> None:
    writer, rec = make_writer(width=40)
    streamed = "| a | b |\n| --- | --- |\n| 1 | 2 |\n"
    feed(writer, TextDelta(streamed), TurnFinished(streamed, ()))
    assert len(rec.chunks) == 1  # the whole table in one aligned chunk
    assert [line for line in rec.lines if line.strip()] == [" a  b", " ────", " 1  2"]


def test_answer_blank_runs_collapse() -> None:
    writer, rec = make_writer(width=40)
    streamed = "one\n\n\n\n\ntwo\n"
    feed(writer, TextDelta(streamed), TurnFinished(streamed, ()))
    assert rec.lines == ["one", "", "two"]


def test_answer_leading_and_trailing_blank_lines_dropped() -> None:
    writer, rec = make_writer(width=40)
    writer.begin_turn("q")
    feed(writer, TextDelta("\n\n\nhello\n\n\n\n"), TurnFinished("\n\n\nhello\n\n\n\n", ()))
    assert rec.lines == ["❯ q", "", "hello"]


def test_answer_long_paragraph_splits_at_whitespace() -> None:
    writer, rec = make_writer(width=40)
    paragraph = " ".join(f"w{i}" for i in range(200))
    feed(writer, TextDelta(paragraph))
    assert len(rec.chunks) == 1  # threshold exceeded mid-line: prefix emitted
    assert rec.text.rstrip("\n")[-1].isdigit()  # split lands on a word end
    feed(writer, TextDelta("\n"), TurnFinished(paragraph + "\n", ()))
    assert rec.text.replace("\n", " ").split() == [f"w{i}" for i in range(200)]


def test_answer_split_waits_for_balanced_inline_markdown() -> None:
    writer, rec = make_writer(width=40)
    ticks_odd = "`a " + "b ``c " * 120  # every boundary holds an odd backtick count
    bolds_odd = "**a " + "x **y **z " * 110  # every boundary holds an odd ** count
    feed(writer, TextDelta(ticks_odd))
    assert rec.chunks == []
    feed(writer, TextDelta(bolds_odd))  # continues the same unfinished line
    assert rec.chunks == []
    feed(writer, TextDelta("\n"), TurnFinished(ticks_odd + bolds_odd + "\n", ()))
    assert rec.text.split().count("x") == 110


# ---- final-only view ----------------------------------------------------------------


def test_final_only_hides_process_and_keeps_error() -> None:
    writer, rec = make_writer(width=80, final_only=True)
    writer.begin_turn("task")
    feed(
        writer,
        ThinkingDelta("plan\n"),
        TextDelta("narration before tools\n"),
        ToolCallStarted(name="Glob", call_id="c1"),
        ToolCallFinished(name="Glob", call_id="c1", ok=True),
        TextDelta("final answer text\n"),
        TurnFinished("final answer text\n", ()),
    )
    text = rec.text
    assert "plan" not in text
    assert "narration" not in text
    assert "Glob" not in text
    assert "❯ task" in text
    assert text.count("final answer text") == 1
    feed(
        writer,
        TurnFailed(
            "model_auth_failed",
            "The API key was rejected.",
            ("Check the key file.",),
            (),
        ),
    )
    assert "error[model_auth_failed]: The API key was rejected." in rec.lines
    assert "  next: Check the key file." in rec.lines


def test_final_only_buffers_answer_until_turn_end() -> None:
    writer, rec = make_writer(width=40, final_only=True)
    feed(writer, TextDelta("slow answer\n"), TurnFinished("slow answer\n", ()))
    assert rec.lines == ["slow answer"]


def test_final_only_still_prints_changed_files() -> None:
    """final-only hides the tool rows but always prints the files line."""
    writer, rec = make_writer(width=60, final_only=True)
    feed(
        writer,
        ToolCallStarted(name="Write", call_id="c1"),
        ToolCallFinished(name="Write", call_id="c1", ok=True),
        TextDelta("answer\n"),
        TurnFinished(
            "answer\n",
            (FileChange("new.py", "created"), FileChange("old.py", "modified")),
        ),
    )
    lines = rec.lines
    assert "answer" in lines
    assert lines[lines.index("answer") + 1 :] == [
        "",
        "Changed 2 files",
        "  │ A  new.py",
        "  │ M  old.py",
    ]
    assert "Write" not in rec.text


# ---- tool rows and detail blocks ------------------------------------------------------


def test_tool_rows_ok_failed_and_detail_toggle() -> None:
    """A failed call is stated as an outcome next to a successful one, not flagged."""
    writer, rec = make_writer(width=200)
    feed(
        writer,
        ToolCallStarted(name="Glob", call_id="c1"),
        ToolCallFinished(name="Glob", call_id="c1", ok=True),
        ToolCallStarted(name="Read", call_id="c2"),
        ToolCallFinished(name="Read", call_id="c2", ok=False, error_code="invalid_pattern"),
    )
    assert rec.lines == ["✓ Glob · ok", "● Read · invalid_pattern"]
    assert len(rec.chunks) == 2
    rec.chunks.clear()
    writer.tool_detail = True
    feed(
        writer,
        ToolCallStarted(name="Read", call_id="c3", arguments={"path": "a.py"}),
        ToolCallFinished(
            name="Read",
            call_id="c3",
            ok=True,
            result={"ok": True, "data": {"path": "a.py", "bytes": 12}},
        ),
    )
    # row and its detail block travel in one chunk with no blank between
    assert len(rec.chunks) == 1
    assert rec.lines == [
        "✓ Read a.py · 12 B",
        "  ├─ path: a.py",
        "  ├─ bytes: 12",
        "  ╰─ ok",
    ]


def test_tool_detail_summarizes_bash_and_write_results() -> None:
    """Bash rows show ``exit_code`` (plus timed_out / truncated / note);
    Write / Edit rows show ``path``, ``change`` and diff stats."""
    writer, rec = make_writer(width=400, tool_detail=True)
    feed(
        writer,
        ToolCallStarted(name="Bash", call_id="c1", arguments={"command": "true"}),
        ToolCallFinished(
            name="Bash",
            call_id="c1",
            ok=True,
            result={
                "ok": True,
                "data": {
                    "exit_code": 3,
                    "stdout": "",
                    "stderr": "",
                    "timed_out": False,
                    "truncated": True,
                    "note": "Output exceeded the 60KiB budget.",
                },
            },
        ),
    )
    # a non-zero exit is an outcome like any other; a time limit cut the
    # command short and is pointed out like a cancelled call
    assert rec.lines[0] == "● Bash true · exit 3 · truncated"
    assert "  ├─ note: Output exceeded the 60KiB budget." in rec.lines
    assert "  ╰─ exit 3 · truncated" in rec.lines
    rec.chunks.clear()
    feed(
        writer,
        ToolCallStarted(name="Bash", call_id="c2", arguments={"command": "sleep 1"}),
        ToolCallFinished(
            name="Bash",
            call_id="c2",
            ok=True,
            result={
                "ok": True,
                "data": {
                    "exit_code": -15,
                    "stdout": "",
                    "stderr": "",
                    "timed_out": True,
                    "truncated": False,
                },
            },
        ),
    )
    assert rec.lines[0] == "⊘ Bash sleep 1 · timed out"
    assert "  ╰─ timed out (exit -15)" in rec.lines
    rec.chunks.clear()
    feed(
        writer,
        ToolCallStarted(name="Write", call_id="c3", arguments={"path": "a.py", "content": "x = 1\n"}),
        ToolCallFinished(
            name="Write",
            call_id="c3",
            ok=True,
            result={"ok": True, "data": {"path": "a.py", "bytes": 12, "change": "created"}},
        ),
    )
    assert rec.lines == [
        "✓ Write a.py · created +1",
        "  │ 1 + x = 1",
        "  ╰─ created · 12 B · +1",
    ]
    rec.chunks.clear()
    feed(
        writer,
        ToolCallStarted(
            name="Edit",
            call_id="c4",
            arguments={"path": "b.py", "old_text": "old\n", "new_text": "new\n"},
        ),
        ToolCallFinished(
            name="Edit",
            call_id="c4",
            ok=True,
            result={"ok": True, "data": {"path": "b.py", "bytes": 5, "change": "modified"}},
        ),
    )
    assert rec.lines == [
        "✓ Edit b.py · +1 -1",
        "  │ 1 - old",
        "  │ 1 + new",
        "  ╰─ modified · 5 B · +1 -1",
    ]


def test_tool_detail_byte_clipping() -> None:
    writer, rec = make_writer(width=400, tool_detail=True)
    big = "x" * (TOOL_DETAIL_DISPLAY_BYTES + 50)
    feed(
        writer,
        ToolCallStarted(name="Read", call_id="c1", arguments={"blob": big}),
        ToolCallFinished(
            name="Read",
            call_id="c1",
            ok=False,
            error_code="too_big",
            result={
                "ok": False,
                "error": {"code": "too_big", "message": "y" * (TOOL_RESULT_DISPLAY_BYTES + 50)},
            },
        ),
    )
    assert len(rec.chunks) == 1
    assert rec.text.count("…[truncated]") == 2  # args and result clipped apart
    rec.chunks.clear()
    feed(
        writer,
        ToolCallStarted(name="Write", call_id="c2", raw_args='{"path": '),
        ToolCallFinished(name="Write", call_id="c2", ok=False, error_code="invalid_params"),
    )
    assert 'args (invalid JSON): {"path":' in rec.text


# ---- turn outcomes ------------------------------------------------------------------


def test_failed_turn_prints_cancelled_rows_next_steps_and_files() -> None:
    writer, rec = make_writer(width=60)
    writer.begin_turn("do it")
    feed(
        writer,
        TextDelta("working on it\n"),
        ToolCallStarted(name="Edit", call_id="c1"),
        TurnFailed(
            "model_auth_failed",
            "The API key was rejected.",
            (
                "Check the key file configured for this model.",
                "Retry the task; if it persists, switch models and check the endpoint again.",
            ),
            (FileChange("a.md", "modified"),),
        ),
    )
    lines = rec.lines
    assert lines.index("working on it") < lines.index("⊘ Edit · cancelled")
    assert lines.index("⊘ Edit · cancelled") < lines.index(
        "error[model_auth_failed]: The API key was rejected."
    )
    assert "  next: Check the key file configured for this model." in lines
    assert "Changed 1 file" in lines
    assert "  │ M  a.md" in lines
    assert lines.index("error[model_auth_failed]: The API key was rejected.") < lines.index(
        "Changed 1 file"
    )
    assert any(line.startswith("    ") for line in lines)  # wrapped next step
    assert all(cell_len(line) <= 60 for line in lines)
    assert "\n\n\n" not in rec.text


def test_cancelled_turn_note_and_files() -> None:
    writer, rec = make_writer(width=60)
    writer.begin_turn("stop me")
    feed(
        writer,
        ToolCallStarted(name="Grep", call_id="c1"),
        TurnCancelled((FileChange("b.md", "created"),)),
    )
    assert rec.lines == [
        "❯ stop me",
        "",
        "⊘ Grep · cancelled",
        "",
        "turn cancelled.",
        "",
        "Changed 1 file",
        "  │ A  b.md",
    ]


def test_interim_narration_stays_visible_before_tools() -> None:
    writer, rec = make_writer(width=60)
    feed(
        writer,
        TextDelta("Let me look.\n"),
        ToolCallStarted(name="Glob", call_id="c1"),
        ToolCallFinished(name="Glob", call_id="c1", ok=True),
        TextDelta("Here is what I found.\n"),
        TurnFinished("Here is what I found.\n", ()),
    )
    assert rec.text.count("Let me look.") == 1
    assert rec.text.count("Here is what I found.") == 1
    assert "✓ Glob · ok" in rec.text


# ---- TurnFinished remainder ------------------------------------------------------


def test_turn_finished_remainder_matches_streamed() -> None:
    writer, rec = make_writer(width=60)
    feed(writer, TextDelta("Hello\nworld\n"), TurnFinished("Hello\nworld\n", ()))
    assert rec.lines == ["Hello", "world"]


def test_turn_finished_emits_only_unstreamed_tail() -> None:
    writer, rec = make_writer(width=60)
    feed(writer, TextDelta("Hello\n"), TurnFinished("Hello\nworld\n", ()))
    assert rec.lines == ["Hello", "world"]


def test_turn_finished_prints_reply_without_trailing_newline() -> None:
    writer, rec = make_writer(width=60)
    feed(writer, TextDelta("Hello\n"), TurnFinished("Hello\nworld", ()))
    assert rec.lines == ["Hello", "world"]


def test_turn_finished_mismatched_reply_is_printed_whole() -> None:
    writer, rec = make_writer(width=60)
    feed(writer, TextDelta("abc\n"), TurnFinished("totally different\n", ()))
    assert rec.lines == ["totally different"]


def test_turn_finished_without_streamed_text() -> None:
    writer, rec = make_writer(width=60)
    feed(writer, TurnFinished("only reply\n", ()))
    assert rec.lines == ["only reply"]


def test_turn_finished_empty_reply_and_no_stream() -> None:
    writer, rec = make_writer(width=60)
    writer.begin_turn("q")
    feed(writer, TurnFinished("", ()))
    assert rec.lines == ["❯ q"]
    assert len(rec.chunks) == 1


# ---- files note ------------------------------------------------------------------


def test_files_note_lists_created_and_modified_with_change_kinds() -> None:
    writer, rec = make_writer(width=60)
    feed(
        writer,
        TextDelta("answer\n"),
        TurnFinished(
            "answer\n",
            (FileChange("new.py", "created"), FileChange("old.py", "modified")),
        ),
    )
    assert rec.lines == [
        "answer",
        "",
        "Changed 2 files",
        "  │ A  new.py",
        "  │ M  old.py",
    ]
    rec.chunks.clear()
    feed(writer, TurnFailed("boom", "bad", (), (FileChange("x.md", "modified"),)))
    assert rec.lines == [
        "",
        "error[boom]: bad",
        "",
        "Changed 1 file",
        "  │ M  x.md",
    ]


def test_files_note_after_tool_rows_gets_blank() -> None:
    writer, rec = make_writer(width=60)
    feed(
        writer,
        ToolCallStarted(name="Glob", call_id="c1"),
        ToolCallFinished(name="Glob", call_id="c1", ok=True),
        TurnFinished("", (FileChange("new.py", "created"),)),
    )
    assert rec.lines == [
        "✓ Glob · ok",
        "",
        "Changed 1 file",
        "  │ A  new.py",
    ]


def test_files_note_aggregates_turn_diff_stats_and_aligns_columns() -> None:
    writer, rec = make_writer(width=60)
    feed(
        writer,
        ToolCallStarted(
            name="Write",
            call_id="c1",
            arguments={"file_path": "src/new.py", "content": "a\nb\nc\n"},
        ),
        ToolCallFinished(
            name="Write",
            call_id="c1",
            ok=True,
            result={"ok": True, "data": {"path": "src/new.py", "change": "created"}},
        ),
        ToolCallStarted(
            name="Edit",
            call_id="c2",
            arguments={
                "file_path": "AGENTS.md",
                "old_string": "old1\nold2\n",
                "new_string": "new1\n",
            },
        ),
        ToolCallFinished(
            name="Edit",
            call_id="c2",
            ok=True,
            result={"ok": True, "data": {"path": "AGENTS.md", "change": "modified"}},
        ),
        TextDelta("Done.\n"),
        TurnFinished(
            "Done.\n",
            (
                FileChange("src/new.py", "created"),
                FileChange("AGENTS.md", "modified"),
                FileChange("bash.txt", "modified"),
            ),
        ),
    )
    tail = rec.lines[-4:]
    assert tail == [
        "Changed 3 files",
        "  │ A  src/new.py  +3",
        "  │ M  AGENTS.md   +1 -2",
        "  │ M  bash.txt",
    ]


def test_files_note_folds_over_six_files_and_expands_on_tool_detail() -> None:
    changes = tuple(FileChange(f"src/f{i}.py", "modified") for i in range(8))
    closed_writer, closed_rec = make_writer(width=60, tool_detail=False)
    feed(closed_writer, TurnFinished("", changes))
    assert closed_rec.lines == [
        "Changed 8 files",
        "  │ M  src/f0.py",
        "  │ M  src/f1.py",
        "  │ M  src/f2.py",
        "  │ M  src/f3.py",
        "  │ M  src/f4.py",
        "  │ … and 3 more  (ctrl+o)",
    ]

    opened_writer, opened_rec = make_writer(width=60, tool_detail=True)
    feed(opened_writer, TurnFinished("", changes))
    assert opened_rec.lines == [
        "Changed 8 files",
        *(f"  │ M  src/f{i}.py" for i in range(8)),
    ]


def test_files_note_clips_long_paths_from_left_to_preserve_filename() -> None:
    long_path = "src/very/deeply/nested/package/module_name.py"
    writer, rec = make_writer(width=32)
    feed(writer, TurnFinished("", (FileChange(long_path, "modified"),)))
    assert len(rec.lines) == 2
    assert rec.lines[0] == "Changed 1 file"
    assert rec.lines[1].startswith("  │ M  …")
    assert rec.lines[1].endswith("module_name.py")
    assert all(cell_len(line) <= 32 for line in rec.lines)


# ---- post_line, divider, finish_turn, width ----------------------------------------


def test_post_line_wraps_note_and_error() -> None:
    writer, rec = make_writer(width=30)
    writer.post_line("queued while busy " * 3, "note")
    rows = rec.lines
    assert len(rows) >= 2
    assert all(row.startswith("  ") for row in rows[1:])
    assert all(cell_len(row) <= 30 for row in rows)
    assert " ".join(rows).split() == ["queued", "while", "busy"] * 3
    rec.chunks.clear()
    writer.post_line("short error", "error")
    assert len(rec.chunks) == 1
    assert rec.lines == ["", "short error"]  # kind change inserts one blank


def test_post_line_rejects_unknown_kind() -> None:
    writer, _ = make_writer(width=40)
    with pytest.raises(ValueError):
        writer.post_line("x", "banner")


def test_divider_pads_to_width_and_wraps_when_overlong() -> None:
    writer, rec = make_writer(width=30)
    writer.divider("mid")
    assert len(rec.chunks) == 1
    row = rec.lines[0]
    assert row.startswith("── mid ")
    assert set(row) == {"─", " ", "m", "i", "d"}
    assert cell_len(row) == 30
    rec.chunks.clear()
    writer.divider("way too long section title here")
    assert len(rec.lines) >= 2
    assert all(cell_len(row) <= 30 for row in rec.lines)
    assert " ".join(rec.lines).split() == "way too long section title here".split()


def test_finish_turn_flushes_pending_text_and_abandons_calls() -> None:
    writer, rec = make_writer(width=40)
    writer.finish_turn()  # safe when no turn is active
    assert rec.chunks == []
    feed(writer, TextDelta("held line"))
    writer.finish_turn()
    assert "held line" in rec.lines
    rec.chunks.clear()
    feed(writer, ToolCallStarted(name="Edit", call_id="c1"))
    writer.finish_turn()
    assert rec.lines == ["", "⊘ Edit · cancelled"]  # text -> tool separator blank
    snapshot = rec.text
    writer.finish_turn()
    assert rec.text == snapshot  # idempotent


def test_width_change_applies_to_later_output() -> None:
    writer, rec = make_writer(width=40)
    writer.begin_turn("word " * 12)
    assert all(cell_len(row) <= 40 for row in rec.lines)
    writer.width = 20
    rec.chunks.clear()
    writer.post_line("word " * 12, "note")
    assert all(cell_len(row) <= 20 for row in rec.lines)
    assert " ".join(rec.lines).split() == ["word"] * 12


# ---- emission invariants and palette -----------------------------------------------


def test_every_chunk_is_whole_lines_and_plain_by_default() -> None:
    writer, rec = make_writer(width=36)
    run_scenario(writer)
    assert rec.chunks
    for chunk in rec.chunks:
        assert chunk.endswith("\n")
        for line in chunk.split("\n")[:-1]:
            assert line == line.rstrip(), f"trailing whitespace: {line!r}"
    assert "\n\n\n" not in rec.text
    assert "\x1b" not in rec.text
    assert "error[model_auth_failed]: rejected" in rec.lines


def test_palette_styles_lines_with_sgr() -> None:
    palette = TranscriptPalette(
        user=Style(color="blue"),
        thinking=Style(color="grey37"),
        text=Style(color="red"),
        tool=Style(color="green"),
        error=Style(color="yellow"),
    )
    writer, rec = make_writer(width=60, palette=palette)
    run_scenario(writer)
    user_chunk = next(chunk for chunk in rec.chunks if "❯" in strip_sgr(chunk))
    tool_chunk = next(chunk for chunk in rec.chunks if "✓ Glob · ok" in strip_sgr(chunk))
    error_chunk = next(chunk for chunk in rec.chunks if "next" in strip_sgr(chunk))
    assert "\x1b[" in user_chunk
    assert "\x1b[" in tool_chunk
    assert "\x1b[" in error_chunk
    assert "error[model_auth_failed]: rejected" in strip_sgr(error_chunk)
    styled = [chunk for chunk in rec.chunks if "\x1b[" in chunk]
    assert len(styled) >= 5


def test_tool_outcomes_stay_out_of_the_error_color_and_turn_errors_keep_it() -> None:
    """A non-zero exit, a failed call and a timed-out command are stated without
    the error color or a failure glyph; the turn failing is what keeps it."""
    from snow_agent.entrypoints.agent_tui.palette import default_transcript_palette

    error_rgb = "224;108;117"  # SNOW_COLORS["error"] #E06C75
    writer, rec = make_writer(width=110, palette=default_transcript_palette(), tool_detail=True)
    feed(
        writer,
        ToolCallStarted(name="Bash", call_id="b1", arguments={"command": "mvn -v"}),
        ToolCallFinished(
            name="Bash",
            call_id="b1",
            ok=True,
            result={
                "ok": True,
                "data": {"exit_code": 127, "stdout": "", "stderr": "mvn: command not found\n"},
            },
        ),
        ToolCallStarted(name="Read", call_id="r1", arguments={"path": "missing.py"}),
        ToolCallFinished(
            name="Read",
            call_id="r1",
            ok=False,
            error_code="not_found",
            result={"ok": False, "error": {"code": "not_found", "message": "Path 'missing.py' does not exist."}},
        ),
        ToolCallStarted(name="Bash", call_id="b2", arguments={"command": "sleep 1000"}),
        ToolCallFinished(
            name="Bash",
            call_id="b2",
            ok=True,
            result={
                "ok": True,
                "data": {"exit_code": -15, "stdout": "", "stderr": "", "timed_out": True},
            },
        ),
    )
    tool_text = rec.text
    plain = strip_sgr(tool_text)
    assert "● Bash mvn -v · exit 127" in plain
    assert "● Read missing.py · not_found" in plain
    assert "error[not_found]: Path 'missing.py' does not exist." in plain
    assert "⊘ Bash sleep 1000 · timed out" in plain
    assert "✗" not in plain and "failed" not in plain
    # stderr keeps the color as a stream label; no other line of a tool row does
    stderr_lines = [line for line in tool_text.splitlines() if "command not found" in strip_sgr(line)]
    assert stderr_lines and all(error_rgb in line for line in stderr_lines)
    others = [line for line in tool_text.splitlines() if line not in stderr_lines]
    assert others and all(error_rgb not in line for line in others)

    feed(writer, TurnFailed("model_auth_failed", "rejected", ("retry",), ()))
    error_chunk = next(
        chunk for chunk in rec.chunks if "error[model_auth_failed]: rejected" in strip_sgr(chunk)
    )
    assert error_rgb in error_chunk


# ---- steer injection blocks ---------------------------------------------------------


def _steer_event(*texts: str) -> Any:
    from snow_agent.core.agent_inbox import InboxItem

    return SteerInjected(
        items=tuple(
            InboxItem(index + 1, text, "steer") for index, text in enumerate(texts)
        )
    )


def test_steer_block_flushes_answer_then_prints_and_keeps_streaming() -> None:
    writer, rec = make_writer(width=60)
    writer.begin_turn("task")
    feed(writer, TextDelta("narration before the steer\n"))
    feed(writer, _steer_event("actually check notes/"))
    feed(writer, TextDelta("after steer"))
    feed(writer, TurnFinished("after steer", ()))
    lines = rec.lines
    assert lines[0] == "❯ task"
    assert "narration before the steer" in lines  # normal mode keeps it visible
    steer_index = lines.index("❯ actually check notes/")
    assert steer_index > lines.index("narration before the steer")
    assert "after steer" in lines
    # the reply after the steer prints once (no duplicated tail)
    assert lines.count("after steer") == 1


def test_steer_block_uses_regular_user_message_layout() -> None:
    writer, rec = make_writer(width=30)
    writer.begin_turn("task")
    feed(writer, _steer_event("first line\nsecond line"))
    # the steer block opens with the standard blank separator after the user block
    assert rec.lines == ["❯ task", "", "❯ first line", "  second line"]


def test_steer_block_merges_items_into_one_chunk() -> None:
    writer, rec = make_writer(width=60)
    writer.begin_turn("task")
    feed(writer, _steer_event("steer one", "steer two"))
    # one steer block chunk after the user block: both items share it
    assert len(rec.chunks) == 2
    assert rec.chunks[1] == "\n❯ steer one\n❯ steer two\n"


def test_final_only_still_prints_the_steer_block() -> None:
    writer, rec = make_writer(width=60, final_only=True)
    writer.begin_turn("task")
    feed(writer, TextDelta("narration to drop\n"))
    feed(writer, _steer_event("pivot now"))
    feed(writer, TextDelta("the answer\n"), TurnFinished("the answer\n", ()))
    text = rec.text
    assert "narration to drop" not in text  # unprinted narration is dropped
    assert "❯ pivot now" in rec.lines
    assert "the answer" in rec.lines


def test_cancelled_and_failed_turns_note_rolled_back_steers() -> None:
    writer, rec = make_writer(width=70)
    writer.begin_turn("task")
    feed(writer, _steer_event("rolled away"))
    from snow_agent.core.agent_inbox import InboxItem

    rolled = (InboxItem(1, "rolled away", "steer"),)
    feed(writer, TurnCancelled((), rolled_back_steers=rolled))
    assert "turn cancelled." in rec.lines
    cancelled_note = " ".join(rec.text.split())
    assert (
        "note: 1 mid-turn steer(s) rolled back with the cancelled turn;"
        " pending items kept." in cancelled_note
    )
    feed(writer, TurnFailed("model_auth_failed", "rejected", ("retry",), (), rolled))
    failed_note = " ".join(rec.text.split())
    assert (
        "note: 1 mid-turn steer(s) rolled back with the failed turn;"
        " pending items kept." in failed_note
    )


def test_terminal_outcomes_without_steers_print_no_rollback_note() -> None:
    writer, rec = make_writer(width=70)
    writer.begin_turn("task")
    feed(writer, TurnCancelled(()))
    assert "turn cancelled." in rec.lines
    assert not any("rolled back" in line for line in rec.lines)


def test_steer_uses_user_style() -> None:
    from snow_agent.core.agent_inbox import InboxItem

    palette = TranscriptPalette(user=Style(color="red"))
    writer, rec = make_writer(width=60, palette=palette)
    writer.begin_turn("task")
    feed(writer, SteerInjected(items=(InboxItem(1, "styled", "steer"),)))
    assert "\x1b[31mstyled" in rec.chunks[-1]


# ---- goal loop blocks (append-only like every other block) ------------------------------


def _goal_snapshot(status: str, stop_reason: str | None) -> GoalSnapshot:
    return GoalSnapshot(
        goal_id="g-0123456789ab",
        objective="make the tests pass\nsecond line",
        criteria=GoalCriteria(checks=("pytest -q",), reviewer=True),
        budget=GoalBudget(max_rounds=8),
        status=status,
        verify_phase=None,
        current_round=2,
        completed_rounds=1,
        consecutive_stalls=1,
        active_elapsed_seconds=12.4,
        stop_reason=stop_reason,
        pending_steering=(),
        steering_history=(),
        rounds=(),
        total_files=(),
        last_feedback=None,
    )


def _check_outcome(passed: bool) -> CheckOutcome:
    return CheckOutcome(
        command="pytest -q",
        exit_code=0 if passed else 1,
        timed_out=False,
        passed=passed,
        duration_ms=1200,
        stdout_excerpt="ok-line\n",
        stderr_excerpt="boom\n",
        truncated=False,
    )


def test_goal_blocks_append_in_order() -> None:
    """One goal run renders as divider + summary blocks in event order; the
    objective preview keeps its first line only."""
    writer, rec = make_writer(width=100)
    writer.goal_started(_goal_snapshot("working", None))
    writer.goal_round_started(2, 8, ("also add tests",))
    writer.goal_check_result(1, 2, _check_outcome(True))
    writer.goal_check_result(2, 2, _check_outcome(False))
    writer.goal_review_verdict(
        2, ReviewVerdict(verdict="continue", summary="b is missing", gaps=("b.md missing",))
    )
    writer.goal_terminal(_goal_snapshot("paused", "max_rounds_reached"))
    text = rec.text
    assert text.index("goal started · max 8 rounds · 1 check + reviewer") < text.index(
        "goal round 2/8"
    )
    assert "make the tests pass" in text and "second line" not in text
    assert "steering applied: also add tests" in text
    assert text.index("✓ check [1/2] pytest -q · ok · 1.2s") < text.index(
        "✗ check [2/2] pytest -q · exit 1 · 1.2s"
    )
    assert "  ╰─ boom" in text  # failing check shows concise error excerpt even in compact view
    assert text.index("● review [continue] · b is missing") < text.index(
        "goal paused · 1/8 rounds · 12s active"
    )
    assert "  ╰─ gap: b.md missing" in text
    assert (
        "goal paused (max_rounds_reached); extend with /goal resume --max-rounds N." in text
    )
    assert "ok-line" not in text  # stdout preview needs tool detail


def test_goal_rows_follow_view_switches() -> None:
    """final-only hides passing check rows only: failures, review verdicts and
    the terminal summary always print. ctrl+o / ctrl+t apply to later output."""
    writer, rec = make_writer(width=100, final_only=True)
    writer.goal_check_result(1, 2, _check_outcome(True))
    writer.goal_check_result(2, 2, _check_outcome(False))
    writer.goal_review_verdict(1, ReviewVerdict(verdict="achieved", summary="goal met"))
    writer.goal_terminal(_goal_snapshot("achieved", "achieved"))
    text = rec.text
    assert "check [1/2]" not in text
    assert "✗ check [2/2] pytest -q · exit 1" in text
    assert "✓ review [achieved] · goal met" in text
    assert "Goal achieved · All criteria passed" in text
    assert "stdout:" not in text
    # Both switches on: the passing row returns and carries the captured output.
    writer.tool_detail = True
    writer.final_only = False
    writer.goal_check_result(1, 1, _check_outcome(False))
    writer.goal_review_verdict(
        1,
        ReviewVerdict(
            verdict="continue", summary="s", gaps=("g",), evidence=("src/a.py",)
        ),
    )
    tail = rec.text[len(text) :]
    assert "  ├─ stdout:" in tail and "  │  ok-line" in tail
    assert "  ├─ stderr:" in tail and "  │  boom" in tail
    assert "evidence: src/a.py" in tail


# ---- visual palette, lightweight Markdown and smooth streaming ----------------


def _has_bg_sgr(text: str) -> bool:
    for match in re.finditer(r"\x1b\[([0-9;]*)m", text):
        params = [int(p) for p in match.group(1).split(";") if p]
        idx = 0
        while idx < len(params):
            code = params[idx]
            if code == 38:
                # Foreground extended color: 38;5;N or 38;2;R;G;B
                if idx + 1 < len(params) and params[idx + 1] == 5:
                    idx += 3
                elif idx + 1 < len(params) and params[idx + 1] == 2:
                    idx += 5
                else:
                    idx += 1
                continue
            if code == 48 or 40 <= code <= 47 or 100 <= code <= 107:
                return True
            idx += 1
    return False


def test_command_result_keeps_semantic_styles_and_wraps_as_one_block() -> None:
    from rich.cells import cell_len

    from snow_agent.entrypoints.agent_tui.palette import default_transcript_palette
    from snow_agent.entrypoints.agent_tui.presentation import detail_rows

    writer, rec = make_writer(width=28, palette=default_transcript_palette())
    writer.final_only = True
    writer.post_result(
        "Session",
        detail_rows([("Workspace", "/a/path with spaces [literal]"), ("State", "Ready")]),
    )
    assert len(rec.chunks) == 1
    raw = rec.chunks[0]
    rows = strip_sgr(raw).splitlines()
    assert rows[0] == "Session"
    assert rows[1].index("/a/") == rows[-1].index("Ready")
    assert "[literal]" in rows[2]
    assert all(cell_len(row) <= 28 for row in rows)
    assert "\x1b[1;38;2;91;141;239mSession" in raw
    assert "\x1b[38;2;116;128;148mWorkspace\x1b[0m  /a/path" in raw
    assert not _has_bg_sgr(raw)


def test_default_palette_has_no_background_fills_and_separates_note_from_success() -> None:
    from snow_agent.entrypoints.agent_tui.palette import default_transcript_palette

    writer, rec = make_writer(width=60, palette=default_transcript_palette())
    writer.begin_turn("check styling")
    feed(writer, ThinkingDelta("pondering\n"))
    feed(
        writer,
        TextDelta(
            "# Top Title\n\n"
            "## Second Title\n\n"
            "Use `inline_fn()` and **bold**.\n\n"
            "- item one\n\n"
            "> a short quote\n\n"
            "| col | val |\n| --- | --- |\n| k | v |\n\n"
            "```python\n"
            "def greet(name: str) -> str:\n"
            "    return f'hi {name}'\n"
            "```\n"
        ),
        TurnFinished("", (FileChange("demo.py", "modified"),)),
    )
    writer.post_line("ordinary system note", "note")
    writer.goal_terminal(_goal_snapshot("achieved", "achieved"))
    writer.goal_terminal(_goal_snapshot("paused", "user_paused"))
    writer.post_line("hard failure", "error")

    full = rec.text
    assert not _has_bg_sgr(full), f"unexpected background SGR in transcript: {full!r}"
    plain = strip_sgr(full)
    # H1 is left-aligned with no box characters around it
    h1_line = next(line for line in plain.splitlines() if "Top Title" in line)
    assert h1_line == "Top Title"
    assert not any(ch in plain for ch in ("┏", "┓", "┃", "▌"))
    # Code block has language cap, thin left border, and syntax-highlight SGR
    assert "╭─ python" in plain
    assert "│ def greet(name: str) -> str:" in plain
    assert "╰─" in plain
    code_chunk = next(c for c in rec.chunks if "def greet" in strip_sgr(c))
    assert "\x1b[" in code_chunk
    # Blockquote uses thin left border
    assert "│ a short quote" in plain
    # Ordinary note uses a different SGR style than success / file badges
    note_chunk = next(c for c in rec.chunks if "ordinary system note" in strip_sgr(c))
    files_chunk = next(c for c in rec.chunks if "Changed 1 file" in strip_sgr(c))
    assert "│ M  demo.py" in strip_sgr(files_chunk)
    achieved_chunk = next(
        c for c in rec.chunks if "Goal achieved · All criteria passed" in strip_sgr(c)
    )
    user_chunk = next(c for c in rec.chunks if "check styling" in strip_sgr(c))
    assert "\x1b[1;38;2;91;141;239m❯ \x1b[0m\x1b[1mcheck styling\x1b[0m" in user_chunk
    paused_chunk = next(c for c in rec.chunks if "goal paused (" in strip_sgr(c))
    error_chunk = next(c for c in rec.chunks if "hard failure" in strip_sgr(c))
    note_sgr = re.findall(r"\x1b\[[0-9;]+m", note_chunk)
    files_sgr = re.findall(r"\x1b\[[0-9;]+m", files_chunk)
    achieved_sgr = re.findall(r"\x1b\[[0-9;]+m", achieved_chunk)
    paused_sgr = re.findall(r"\x1b\[[0-9;]+m", paused_chunk)
    error_sgr = re.findall(r"\x1b\[[0-9;]+m", error_chunk)
    assert note_sgr and files_sgr and achieved_sgr and paused_sgr and error_sgr
    assert "38;2;212;154;69" in files_chunk  # modified badge 'M' uses warning amber
    assert note_sgr[0] != achieved_sgr[0]
    assert paused_sgr[0] != note_sgr[0]
    assert error_sgr[0] != paused_sgr[0]


def test_long_paragraph_and_cjk_stream_smoothly_token_by_token() -> None:
    from snow_agent.entrypoints.agent_tui.palette import default_transcript_palette

    writer, rec = make_writer(width=40, palette=default_transcript_palette())
    tokens = [
        "Streaming ",
        "with **bold** ",
        "and `code()` ",
        "should appear ",
        "incrementally ",
        "before a newline ",
        "ever arrives ",
        "in long replies ",
        "on narrow screens.",
    ]
    for tok in tokens:
        feed(writer, TextDelta(tok))
    # Multiple chunks emitted smoothly while still inside the same paragraph
    assert len(rec.chunks) >= 2
    assert "**" not in strip_sgr(rec.text)
    assert "`" not in strip_sgr(rec.text)
    feed(writer, TextDelta("\n"), TurnFinished("".join(tokens) + "\n", ()))
    final_plain = " ".join(strip_sgr(rec.text).split())
    assert "bold" in final_plain and "code()" in final_plain and "narrow screens." in final_plain

    # Unspaced CJK prose also streams progressively instead of stalling
    cjk_writer, cjk_rec = make_writer(width=30)
    cjk_tokens = [
        "这是一段很长的中文回答，",
        "中间完全没有任何空格，",
        "在模型持续输出的过程中，",
        "应该逐行平滑地呈现出来，",
        "避免长时间停滞后整块弹出。",
    ]
    for tok in cjk_tokens:
        feed(cjk_writer, TextDelta(tok))
    assert len(cjk_rec.chunks) >= 2
    feed(cjk_writer, TextDelta("\n"), TurnFinished("".join(cjk_tokens) + "\n", ()))
    assert "".join(cjk_rec.lines) == "".join(cjk_tokens)


# ---- tool visualization: compact semantics, diff preview, live lifecycle ----


def test_tool_compact_semantics_for_all_tool_categories() -> None:
    """Default compact view surfaces target, outcome, key stats, timing and failure reason."""
    writer, rec = make_writer(width=120)
    feed(
        writer,
        ToolCallStarted(name="Glob", call_id="g1", arguments={"pattern": "src/**/*.py"}),
        ToolCallFinished(
            name="Glob",
            call_id="g1",
            ok=True,
            duration_ms=25,  # sub-threshold: omitted
            result={"ok": True, "data": {"paths": ["src/a.py", "src/b.py"], "truncated": False}},
        ),
        ToolCallStarted(
            name="Grep",
            call_id="gr1",
            arguments={"query": "def foo", "pattern": "src/**/*.py", "regex": True},
        ),
        ToolCallFinished(
            name="Grep",
            call_id="gr1",
            ok=True,
            duration_ms=240,
            result={
                "ok": True,
                "data": {
                    "matches": [
                        {"path": "src/a.py", "line": 3, "text": "def foo():"},
                        {"path": "src/b.py", "line": 8, "text": "def foo_bar():"},
                    ],
                    "truncated": False,
                },
            },
        ),
        ToolCallStarted(
            name="Read",
            call_id="r1",
            arguments={"path": "src/a.py", "start_line": 10, "line_count": 3},
        ),
        ToolCallFinished(
            name="Read",
            call_id="r1",
            ok=True,
            duration_ms=10,
            result={
                "ok": True,
                "data": {
                    "path": "src/a.py",
                    "start_line": 10,
                    "lines": [
                        {"line": 10, "text": "x = 1"},
                        {"line": 11, "text": "y = 2"},
                        {"line": 12, "text": "z = 3"},
                    ],
                    "truncated": True,
                },
            },
        ),
        ToolCallStarted(
            name="Edit",
            call_id="e1",
            arguments={"path": "src/a.py", "old_text": "x = 1\n", "new_text": "x = 10\ny = 20\n"},
        ),
        ToolCallFinished(
            name="Edit",
            call_id="e1",
            ok=True,
            result={"ok": True, "data": {"path": "src/a.py", "bytes": 40, "change": "modified"}},
        ),
        ToolCallStarted(name="Bash", call_id="b1", arguments={"command": "pytest -q"}),
        ToolCallFinished(
            name="Bash",
            call_id="b1",
            ok=True,
            duration_ms=1400,
            result={"ok": True, "data": {"exit_code": 0, "stdout": "4 passed\n", "stderr": ""}},
        ),
        ToolCallStarted(name="Bash", call_id="b2", arguments={"command": "pytest -q tests/bad.py"}),
        ToolCallFinished(
            name="Bash",
            call_id="b2",
            ok=True,
            duration_ms=2100,
            result={
                "ok": True,
                "data": {
                    "exit_code": 1,
                    "stdout": "",
                    "stderr": "FAILED tests/bad.py::test_x - AssertionError: 1 != 2\n",
                    "timed_out": False,
                },
            },
        ),
        ToolCallStarted(
            name="WebSearch", call_id="ws1", arguments={"query": "python difflib"}
        ),
        ToolCallFinished(
            name="WebSearch",
            call_id="ws1",
            ok=True,
            duration_ms=650,
            result={
                "ok": True,
                "data": {
                    "query": "python difflib",
                    "provider": "tavily",
                    "fell_back": True,
                    "results": [{"title": "difflib", "url": "https://docs.python.org"}],
                },
            },
        ),
        ToolCallStarted(
            name="WebFetch", call_id="wf1", arguments={"url": "https://example.com/guide"}
        ),
        ToolCallFinished(
            name="WebFetch",
            call_id="wf1",
            ok=True,
            duration_ms=820,
            result={
                "ok": True,
                "data": {
                    "url": "https://example.com/guide",
                    "title": "Guide",
                    "content_type": "text/html",
                    "text": "hello world",
                },
            },
        ),
        ToolCallStarted(name="Read", call_id="r2", arguments={"path": "missing.py"}),
        ToolCallFinished(
            name="Read",
            call_id="r2",
            ok=False,
            error_code="not_found",
            result={"ok": False, "error": {"code": "not_found", "message": "Path 'missing.py' does not exist."}},
        ),
    )
    lines = rec.lines
    assert "✓ Glob src/**/*.py · 2 files" in lines
    assert "✓ Grep /def foo/ in src/**/*.py · 2 matches in 2 files · 240ms" in lines
    assert "✓ Read src/a.py:10-12 · 3 lines · truncated" in lines
    assert "✓ Edit src/a.py · +2 -1" in lines
    assert "✓ Bash pytest -q · exit 0 · 1.4s" in lines
    assert "● Bash pytest -q tests/bad.py · exit 1 · 2.1s" in lines
    assert "  ╰─ FAILED tests/bad.py::test_x - AssertionError: 1 != 2" in lines
    assert '✓ WebSearch "python difflib" · 1 result (tavily, failover) · 650ms' in lines
    assert "✓ WebFetch https://example.com/guide · Guide · 11 B · 820ms" in lines
    assert "● Read missing.py · not_found" in lines
    assert "  ╰─ Path 'missing.py' does not exist." in lines


def test_search_rows_name_the_path_they_were_scoped_to() -> None:
    """A Glob / Grep that named a ``path`` shows it in the row and in the detail, so
    a scoped search never reads as a workspace-wide one."""
    glob_result = {"ok": True, "data": {"paths": ["notes/a.md"], "truncated": False}}
    grep_result = {
        "ok": True,
        "data": {"matches": [{"path": "notes/a.md", "line": 1, "text": "x"}], "truncated": False},
    }
    scoped = {
        "Glob": {"pattern": "**/*.md", "path": "notes"},
        "Grep": {"pattern": "x", "glob": "**/*.md", "path": "notes"},
    }
    results = {"Glob": glob_result, "Grep": grep_result}
    writer, rec = make_writer(width=120, tool_detail=True)
    for index, name in enumerate(("Glob", "Grep")):
        feed(
            writer,
            ToolCallStarted(name=name, call_id=f"s{index}", arguments=scoped[name]),
            ToolCallFinished(name=name, call_id=f"s{index}", ok=True, result=results[name]),
        )
    assert "✓ Glob **/*.md in notes · 1 file" in rec.lines
    assert "✓ Grep /x/ in **/*.md under notes · 1 match in 1 file" in rec.lines
    assert rec.lines.count("  ├─ path: notes") == 2

    rec.chunks.clear()
    unscoped = {"Glob": {"pattern": "**/*.md"}, "Grep": {"pattern": "x", "glob": "**/*.md"}}
    for index, name in enumerate(("Glob", "Grep")):
        feed(
            writer,
            ToolCallStarted(name=name, call_id=f"w{index}", arguments=unscoped[name]),
            ToolCallFinished(name=name, call_id=f"w{index}", ok=True, result=results[name]),
        )
    # without a ``path`` the rows and the detail read exactly as before
    assert "✓ Glob **/*.md · 1 file" in rec.lines
    assert "✓ Grep /x/ in **/*.md · 1 match in 1 file" in rec.lines
    assert "  ├─ path: notes" not in rec.lines

    rec.chunks.clear()
    # a regular expression reads with its delimiters, literal text in quotes
    for index, arguments in enumerate(
        ({"pattern": "a.b"}, {"pattern": "a.b", "literal": True, "path": "notes"})
    ):
        feed(
            writer,
            ToolCallStarted(name="Grep", call_id=f"q{index}", arguments=arguments),
            ToolCallFinished(name="Grep", call_id=f"q{index}", ok=True, result=grep_result),
        )
    assert "✓ Grep /a.b/ · 1 match in 1 file" in rec.lines
    assert '✓ Grep "a.b" under notes · 1 match in 1 file' in rec.lines

    rec.chunks.clear()
    files_only = {"ok": True, "data": {"matches": [], "files": ["notes/a.md", "notes/b.md"], "truncated": False}}
    feed(
        writer,
        ToolCallStarted(
            name="Grep",
            call_id="f0",
            arguments={"pattern": "x", "output_mode": "files_with_matches"},
        ),
        ToolCallFinished(name="Grep", call_id="f0", ok=True, result=files_only),
    )
    assert "✓ Grep /x/ · 2 files" in rec.lines
    assert rec.lines[-3:] == ["  │  notes/a.md", "  │  notes/b.md", "  ╰─ 2 files"]


def test_edit_write_diff_preview_colors_line_numbers_and_truncation() -> None:
    """Expanded Edit / Write renders line-numbered red/green diffs with no background fill."""
    from snow_agent.core.agent_edit import build_edit_diff_display
    from snow_agent.entrypoints.agent_tui.palette import default_transcript_palette

    writer, rec = make_writer(width=100, palette=default_transcript_palette(), tool_detail=True)
    original = "\n".join(f"row_{i} = {i}" for i in range(1, 16)) + "\n"
    display = build_edit_diff_display(
        path="src/demo.py",
        original=original,
        old_text="row_10 = 10",
        new_text="row_10 = 100\nrow_10b = 101",
    )
    feed(
        writer,
        ToolCallStarted(
            name="Edit",
            call_id="e1",
            arguments={"path": "src/demo.py", "old_text": "row_10 = 10", "new_text": "row_10 = 100\nrow_10b = 101"},
        ),
        ToolCallFinished(
            name="Edit",
            call_id="e1",
            ok=True,
            result={"ok": True, "data": {"path": "src/demo.py", "bytes": 180, "change": "modified"}},
            display=display,
        ),
    )
    raw = rec.text
    assert not _has_bg_sgr(raw)
    plain = strip_sgr(raw)
    assert "✓ Edit src/demo.py · +2 -1" in plain
    assert "│  8   row_8 = 8" in plain
    assert "│ 10 - row_10 = 10" in plain
    assert "│ 10 + row_10 = 100" in plain
    assert "│ 11 + row_10b = 101" in plain
    # Green and red foreground SGR colors appear on added/removed lines
    del_line = next(line for line in raw.splitlines() if "row_10 = 10" in strip_sgr(line) and "-" in strip_sgr(line))
    add_line = next(line for line in raw.splitlines() if "row_10 = 100" in strip_sgr(line))
    assert "224;108;117" in del_line  # SNOW_COLORS["error"] #E06C75
    assert "111;184;135" in add_line  # SNOW_COLORS["success"] #6FB887

    # Long Write diff truncates gracefully with omitted count
    rec.chunks.clear()
    long_content = "\n".join(f"line {i}" for i in range(1, 51)) + "\n"
    feed(
        writer,
        ToolCallStarted(name="Write", call_id="w1", arguments={"path": "big.txt", "content": long_content}),
        ToolCallFinished(
            name="Write",
            call_id="w1",
            ok=True,
            result={"ok": True, "data": {"path": "big.txt", "bytes": len(long_content), "change": "created"}},
        ),
    )
    big_plain = strip_sgr(rec.text)
    assert "✓ Write big.txt · created +50" in big_plain
    assert "… 26 more diff lines omitted" in big_plain


def test_bash_expanded_folded_stdout_stderr_and_final_only_failure_visibility() -> None:
    """Bash expanded view folds long stdout and colors stderr red; the row itself
    never carries the error color, and final-only keeps only what was cut short."""
    from snow_agent.entrypoints.agent_tui.palette import default_transcript_palette

    writer, rec = make_writer(width=100, palette=default_transcript_palette(), tool_detail=True)
    stdout_30 = "\n".join(f"out-{i:02d}" for i in range(1, 31)) + "\n"
    feed(
        writer,
        ToolCallStarted(name="Bash", call_id="b1", arguments={"command": "run-tests"}),
        ToolCallFinished(
            name="Bash",
            call_id="b1",
            ok=True,
            duration_ms=1300,
            result={
                "ok": True,
                "data": {
                    "exit_code": 1,
                    "stdout": stdout_30,
                    "stderr": "fatal: test failure\n",
                    "timed_out": False,
                    "truncated": False,
                },
            },
        ),
    )
    raw = rec.text
    assert not _has_bg_sgr(raw)
    plain = strip_sgr(raw)
    assert "● Bash run-tests · exit 1 · 1.3s" in plain
    assert "├─ stdout (30 lines):" in plain
    assert "out-01" in plain and "out-30" in plain
    assert "… 14 lines omitted …" in plain
    assert "out-15" not in plain
    assert "├─ stderr:" in plain
    err_line = next(line for line in raw.splitlines() if "fatal: test failure" in strip_sgr(line))
    assert "224;108;117" in err_line
    # a non-zero exit is a result: the command, its status and footer stay
    # out of the error color, which stderr keeps only as a stream label
    for marker in ("● Bash run-tests", "╰─ exit 1"):
        line = next(line for line in raw.splitlines() if marker in strip_sgr(line))
        assert "224;108;117" not in line, marker

    # final-only hides every row that reported a result - a failed read and
    # a non-zero exit included - and keeps what the time limit cut short
    fo_writer, fo_rec = make_writer(width=100, final_only=True)
    feed(
        fo_writer,
        ToolCallStarted(name="Read", call_id="ok1", arguments={"path": "ok.py"}),
        ToolCallFinished(name="Read", call_id="ok1", ok=True, result={"ok": True, "data": {"path": "ok.py", "lines": []}}),
        ToolCallStarted(name="Bash", call_id="ok2", arguments={"command": "echo hi"}),
        ToolCallFinished(name="Bash", call_id="ok2", ok=True, result={"ok": True, "data": {"exit_code": 0, "stdout": "hi\n", "stderr": ""}}),
        ToolCallStarted(name="Read", call_id="bad1", arguments={"path": "nope.py"}),
        ToolCallFinished(
            name="Read",
            call_id="bad1",
            ok=False,
            error_code="not_found",
            result={"ok": False, "error": {"code": "not_found", "message": "Path 'nope.py' does not exist."}},
        ),
        ToolCallStarted(name="Bash", call_id="bad2", arguments={"command": "false"}),
        ToolCallFinished(
            name="Bash",
            call_id="bad2",
            ok=True,
            result={"ok": True, "data": {"exit_code": 1, "stdout": "", "stderr": "boom\n"}},
        ),
    )
    assert fo_rec.text == ""
    feed(
        fo_writer,
        ToolCallStarted(name="Bash", call_id="cut1", arguments={"command": "sleep 1000"}),
        ToolCallFinished(
            name="Bash",
            call_id="cut1",
            ok=True,
            result={
                "ok": True,
                "data": {
                    "exit_code": -15,
                    "stdout": "",
                    "stderr": "",
                    "timed_out": True,
                    "note": "The command exceeded the 86400s hard runtime limit.",
                },
            },
        ),
    )
    assert "⊘ Bash sleep 1000 · timed out" in fo_rec.text
    assert "╰─ The command exceeded the 86400s hard runtime limit." in fo_rec.text


def test_live_tool_event_lifecycle_starts_and_converges_in_place() -> None:
    """In live mode, ToolCallStarted emits a running row and finish/cancel updates the same id."""
    events: list[tuple[str, str, str, str]] = []
    writer, _rec = make_writer(width=80)
    writer.visual_thinking = True
    writer.on_tool_event = lambda phase, cid, closed, opened: events.append((phase, cid, closed, opened))
    writer.begin_turn("run tests")
    feed(writer, ToolCallStarted(name="Bash", call_id="c1", arguments={"command": "pytest -q"}))
    assert len(events) == 1
    assert events[0][0] == "start" and events[0][1] == "c1"
    assert events[0][2] == "\n◌ Bash pytest -q …\n"
    feed(
        writer,
        ToolCallFinished(
            name="Bash",
            call_id="c1",
            ok=True,
            duration_ms=1200,
            result={"ok": True, "data": {"exit_code": 0, "stdout": "ok\n", "stderr": ""}},
        ),
    )
    assert len(events) == 2
    assert events[1][0] == "finish" and events[1][1] == "c1"
    assert events[1][2] == "\n✓ Bash pytest -q · exit 0 · 1.2s\n"
    # Second consecutive tool has no leading blank; cancelled converges same id
    feed(writer, ToolCallStarted(name="Bash", call_id="c2", arguments={"command": "sleep 30"}))
    assert events[2][0] == "start" and events[2][2] == "◌ Bash sleep 30 …\n"
    feed(writer, TurnCancelled(()))
    assert events[3][0] == "finish" and events[3][1] == "c2"
    assert events[3][2] == "⊘ Bash sleep 30 · cancelled\n"


def test_final_only_mid_batch_settles_visible_calls_and_filters_new_calls() -> None:
    """ctrl+t inside a tool batch: the visible calls settle in place and the
    calls after it reach the activity page concealed (final-only is on when
    they arrive), so the session history keeps them; no row is printed."""
    updates = []
    writer, rec = make_writer(visual_thinking=True)
    writer.on_tool_activity = lambda phase, key, *_args: updates.append(
        (phase, key, writer.final_only)
    )
    writer.begin_turn("review")
    feed(writer, ToolCallStarted("Read", "a"), ToolCallStarted("Glob", "b"))
    writer.final_only = True
    feed(
        writer,
        ToolCallFinished("Glob", "b", True),
        ToolCallStarted("Read", "c"),
        ToolCallFinished("Read", "c", True),
        TurnCancelled(()),
    )
    assert updates == [
        ("start", "a", False),
        ("start", "b", False),
        ("finish", "b", True),
        ("start", "c", True),
        ("finish", "c", True),
        ("finish", "a", True),
    ]
    assert rec.lines == ["❯ review", "", "turn cancelled."]


def test_final_only_without_the_page_drops_tool_activity_entirely() -> None:
    """Printed straight to a terminal there is no history to replay: the calls
    after ctrl+t are dropped there, in a batch that was already running too."""
    updates = []
    writer, rec = make_writer()
    writer.on_tool_activity = lambda phase, key, *args: updates.append((phase, key))
    feed(writer, ToolCallStarted("Read", "a"))
    writer.final_only = True
    feed(
        writer,
        ToolCallFinished("Read", "a", True),
        ToolCallStarted("Read", "c"),
        ToolCallFinished("Read", "c", True),
        TurnCancelled(()),
    )
    assert updates == []
    assert rec.lines == ["turn cancelled."]


#: A Chinese reply without spaces: the Markdown renderer fills every line of
#: it to the width it renders at.
_CJK_REPLY = "".join(
    (
        "我们不包含文件里没有写明的送达时间：承运商名称和预计送达日期，请您以邮件通知为准。",
        "如有其他问题随时联系我们，也欢迎补充订单号以便进一步核实处理进度。",
    )
) * 4
_CJK_CODE = "```text\n" + "如有其他问题随时联系我们。" * 12 + "\n" + "x" * 150 + "\n```"


def _plain_rows(chunk: str) -> list[str]:
    """The plain rows a newline-terminated chunk carries."""
    rows = chunk.split("\n")
    return [strip_sgr(row) for row in (rows[:-1] if rows[-1] == "" else rows)]


@pytest.mark.parametrize("width", [100, 80, 140, 41])
@pytest.mark.parametrize("styled", [False, True])
def test_page_never_folds_a_full_row_again(width: int, styled: bool) -> None:
    """Rows the page holds are rendered to its width and shown as rendered.

    Rendered at the terminal's full width, a Chinese paragraph and a code row
    filled the last cell; the page then folded each of them a second time into
    a row one wide character short and a lone character on the next row.
    """
    limit = page_width(width)
    writer, recorder = make_writer(
        width=width, palette=TranscriptPalette() if styled else None, visual_thinking=True
    )
    assert writer.row_width == limit
    reply = _CJK_REPLY + "\n\n" + _CJK_CODE + "\n"
    writer.begin_turn("两位不同的顾客，各要一条可以分别复制的客服回复")
    for start in range(0, len(reply), 9):
        feed(writer, TextDelta(reply[start : start + 9]))
    feed(writer, TurnFinished(reply, ()))

    chunks = recorder.chunks
    rows = [row for chunk in chunks for row in _plain_rows(chunk)]
    paragraph = [row for row in rows if row and row[0] not in "❯│╭╰─ "]
    code_rows = [row for row in rows if row.startswith("│ ")]
    # Nothing was lost while the reply streamed in pieces.
    assert "".join(paragraph) == _CJK_REPLY
    assert "不包含文件里没有写明的送达时间：承运商名称和预计送达日期" in _CJK_REPLY
    assert len(paragraph) >= 4 and len(code_rows) >= 3
    # The rows fill the page width and stop there: the wide-character rows a
    # cell short of an odd limit, the narrow-character code row exactly at it.
    assert max(map(cell_len, paragraph)) == limit - limit % 2
    assert max(map(cell_len, code_rows)) == limit
    assert max(map(cell_len, rows)) <= limit
    # The page shows every row as rendered: nothing is folded a second time.
    for chunk in chunks:
        assert [row.plain for row in _Text(chunk).rich_lines(width)] == _plain_rows(chunk)


def test_rows_printed_straight_to_the_terminal_fill_its_width() -> None:
    """Without the live page no cell is reserved: a code row fills the terminal."""
    writer, recorder = make_writer(width=100)
    assert writer.row_width == 100
    feed(writer, TextDelta("\n\n" + _CJK_CODE + "\n"), TurnFinished("\n\n" + _CJK_CODE + "\n", ()))
    code_rows = [row for row in recorder.lines if row.startswith("│ ")]
    assert len(code_rows) >= 3
    assert max(map(cell_len, code_rows)) == 100


@pytest.mark.parametrize("styled", [False, True])
def test_committed_text_keeps_the_rows_the_page_showed(styled: bool) -> None:
    """A row the page folded keeps its fold in the scrollback and the saved turn.

    A block rendered on a wider terminal folds once the page narrows. It
    leaves the page in the rows the page showed, so a line never breaks in
    one place live and in another afterwards.
    """
    from snow_agent.entrypoints.agent_tui.palette import default_transcript_palette

    line = "我们不包含文件里没有写明的送达时间：承运商名称和预计送达日期。" * 2
    writer, recorder = make_writer(
        width=140, palette=default_transcript_palette() if styled else None, visual_thinking=True
    )
    writer.post_line(line, "error")
    chunk = recorder.chunks[-1]
    assert _plain_rows(chunk) == [line]

    # Never on a page: the chunk itself.
    assert _Text(chunk).commit(100) == chunk
    # The terminal narrowed from 140 to 100 columns: the page folds the row
    # before its last cell and the scrollback keeps those rows.
    block = _Text(chunk)
    shown = block.rich_lines(100)
    assert [cell_len(row.plain) for row in shown] == [98, cell_len(line) - 98]
    committed = block.commit(100)
    assert _plain_rows(committed) == [row.plain for row in shown]
    # The styles of the folded rows survive.
    assert ("\x1b[" in committed) is styled
    assert strip_sgr(committed) == "".join(row.plain + "\n" for row in shown)


def test_incomplete_file_list_warning_survives_replay() -> None:
    from snow_agent.core.agent_session_store import ReplayTurn
    from snow_agent.core.model_messages import NeutralMessage, TextPart

    writer, live = make_writer(width=80)
    writer.begin_turn("edit")
    feed(writer, TurnFinished("done", (FileChange("x", "modified"),), files_incomplete=True))
    turn = ReplayTurn((
        NeutralMessage("user", (TextPart("edit"),)),
        NeutralMessage("assistant", (TextPart("done"),)),
    ), ({"path": "x", "change": "modified"},), None, files_incomplete=True)
    writer, replay = make_writer(width=80)
    writer.replay_session("id", [turn], total_turns=1, model_id="m")
    for output in (live, replay):
        assert strip_sgr(output.text).count("File list may be incomplete.") == 1
