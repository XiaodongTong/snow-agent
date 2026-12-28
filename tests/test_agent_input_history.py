"""Input history kept per workspace across chat sessions."""

from __future__ import annotations

import json
import os
from pathlib import Path

from _platform_checks import assert_private
from snow_agent.core.agent_images import ImagePart, ImagePrompt, ImageSpan
from snow_agent.core.agent_input_history import (
    _INPUT_HISTORY_COMPACT_OVER,
    _INPUT_HISTORY_KEEP,
    INPUT_HISTORY_LIMIT,
    append_input_history,
    load_input_history,
)

PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="


def _history_file() -> Path:
    return Path(os.environ["SNOW_AGENT_CONFIG_DIR"]) / "input-history.jsonl"


def test_history_is_kept_per_workspace_and_private(tmp_path: Path) -> None:
    one, other = tmp_path / "one", tmp_path / "other"
    append_input_history(one, "first message")
    append_input_history(other, "elsewhere")
    append_input_history(one, "second message\nwith a newline")
    append_input_history(one, "   ")  # blank drafts are not recorded

    assert load_input_history(one) == ["first message", "second message\nwith a newline"]
    assert load_input_history(other) == ["elsewhere"]
    assert load_input_history(tmp_path / "never-seen") == []
    # relative and symlinked spellings name the same workspace
    (tmp_path / "link").symlink_to(one, target_is_directory=True)
    assert load_input_history(tmp_path / "link") == load_input_history(one)
    assert load_input_history(tmp_path / "one" / ".." / "one") == load_input_history(one)
    assert_private(_history_file(), 0o600)


def test_load_collapses_consecutive_duplicates_and_keeps_the_latest(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    newest = INPUT_HISTORY_LIMIT + 39
    for index in range(newest + 1):
        append_input_history(workspace, f"message {index}")
    append_input_history(workspace, f"message {newest}")
    append_input_history(tmp_path / "other", "in between")
    append_input_history(workspace, f"message {newest}")  # consecutive for this workspace

    history = load_input_history(workspace)
    assert len(history) == INPUT_HISTORY_LIMIT
    assert history[0] == "message 40"
    assert history[-1] == f"message {newest}"
    assert all(earlier != later for earlier, later in zip(history, history[1:], strict=False))


def test_image_drafts_stay_in_the_session(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    image = ImagePart(1, PNG)
    draft = ImagePrompt("look [Image #1] here", (ImageSpan(5, image),))

    append_input_history(workspace, draft)
    append_input_history(workspace, "plain")

    assert load_input_history(workspace) == ["plain"]


def test_damaged_lines_are_skipped_and_a_long_file_is_cut_back(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    path = _history_file()
    path.parent.mkdir(parents=True)
    good = [
        json.dumps({"project": str(workspace), "text": f"old {index}"})
        for index in range(_INPUT_HISTORY_COMPACT_OVER + 5)
    ]
    path.write_text(
        "\n".join(
            ["not json", '{"project": 1, "text": "odd"}', '{"text": "no project"}', *good]
        )
        + "\n"
        + '{"project": ',  # a torn last line
        encoding="utf-8",
    )

    history = load_input_history(workspace)

    newest = _INPUT_HISTORY_COMPACT_OVER + 4
    assert len(history) == INPUT_HISTORY_LIMIT
    assert history[0] == f"old {newest - INPUT_HISTORY_LIMIT + 1}"
    assert history[-1] == f"old {newest}"
    assert path.read_text(encoding="utf-8").count("\n") == _INPUT_HISTORY_KEEP
    assert load_input_history(workspace) == history


def test_an_unusable_config_directory_never_raises(tmp_path: Path, monkeypatch) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(blocker / "config"))
    workspace = tmp_path / "ws"

    append_input_history(workspace, "message")

    assert load_input_history(workspace) == []
