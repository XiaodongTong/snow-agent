"""The tool-side blocks of a turn: live and finished tool rows, Steer blocks,
the error and files notes of a failed or finished turn, and the completion
rows of background commands and subagents. Rows are rendered by
``tool_render``; this module sequences them onto the page and scrollback.
"""

from __future__ import annotations

import time
from typing import Any

from ...core.agent_background import (
    BackgroundDelivery,
    SubagentNotification,
    background_delivery_id,
)
from ...core.agent_events import ToolCallFinished, ToolCallStarted
from ...core.agent_inbox import InboxItem
from ...core.agent_plan import INTERACTIVE_TOOLS
from ...core.agent_tool_params import canonical_arguments
from ...core.agent_worktree import ENTER_WORKTREE_TOOL
from .tool_detail import data_dict, resolve_diff
from .tool_render import (
    DURATION_DISPLAY_MIN_MS,
    is_background_interrupted,
    is_tool_interrupted,
    render_background_completed,
    render_files_changed,
    render_tool_cancelled,
    render_tool_finished,
    render_tool_running,
)
from .transcript_blocks import _BlockEmitter

_CARD_TOOLS = INTERACTIVE_TOOLS | frozenset({ENTER_WORKTREE_TOOL})


class _ToolBlocks(_BlockEmitter):
    """Tool calls of the active turn and its outcome notes."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Transcript-level state: each background completion prints once.
        self._printed_bg_ids: set[str] = set()
        # Per-turn state (reset by the writer's ``_reset_turn``).
        self._calls: dict[str, dict[str, Any]] = {}
        self._file_diffs: dict[str, tuple[int, int]] = {}

    def show_background_completed(self, notification: BackgroundDelivery) -> None:
        """Append one completion row per background run.

        Final-only keeps only what was cut short (a time limit, a stopped
        child); a non-zero exit or a failed child is a result the model
        handled, told like any other completed work.
        """
        run_id = background_delivery_id(notification)
        if run_id in self._printed_bg_ids:
            return
        self._printed_bg_ids.add(run_id)
        if isinstance(notification, SubagentNotification):
            result = notification.result
            if self.final_only and not is_tool_interrupted("Subagent", result["ok"], result):
                return
            data = data_dict(result) or {}
            duration_ms = notification.duration_ms
            if duration_ms is None and isinstance(data.get("duration_ms"), int):
                duration_ms = data["duration_ms"]
            args: dict[str, Any] = {"role": notification.role}
            if notification.title:
                args["title"] = notification.title
            if notification.display_id and "display_id" not in data:
                result = {**result, "data": {**data, "display_id": notification.display_id}}
            closed_rows, opened_rows = render_tool_finished(
                {"name": "Subagent", "arguments": args, "envelope": result},
                ok=result["ok"],
                error_code=(result.get("error") or {}).get("code"),
                duration_ms=duration_ms,
                width=self.row_width,
                style_for=self._style,
            )
        else:
            if self.final_only and not is_background_interrupted(notification):
                return
            closed_rows, opened_rows = render_background_completed(
                notification, width=self.row_width, style_for=self._style
            )
        self._emit_tool_pair(
            call_id=f"bg-done-{run_id}",
            kind="tool",
            closed_rows=closed_rows,
            opened_rows=opened_rows,
            live=False,
            lead_blank=False,
        )

    # ---- tools and turn outcome ------------------------------------------------

    def _activity_meta(
        self,
        entry: dict[str, Any],
        *,
        ok: bool = True,
        error_code: str | None = None,
        duration_ms: int | None = None,
        cancelled: bool = False,
    ) -> dict[str, Any] | None:
        if entry["name"] in _CARD_TOOLS:
            return None
        return {
            "name": entry["name"],
            "arguments": entry.get("arguments"),
            "ok": ok,
            "error_code": error_code,
            "envelope": entry.get("envelope"),
            "display": entry.get("display"),
            "duration_ms": duration_ms,
            "cancelled": cancelled,
        }

    def _start_call(self, event: ToolCallStarted) -> None:
        if event.name in _CARD_TOOLS and self.on_card is not None:
            self.on_card(event.name, event.arguments if isinstance(event.arguments, dict) else {})
        entry: dict[str, Any] = {
            "name": event.name,
            # Read the arguments under their declared names, whatever spelling
            # the model sent.
            "arguments": (
                canonical_arguments(event.name, event.arguments)[0]
                if isinstance(event.arguments, dict)
                else event.arguments
            ),
            "raw_args": event.raw_args,
            "envelope": None,
            "display": None,
            "finished": False,
            "started_at": time.monotonic(),
            "live": False,
            "lead_blank": False,
        }
        self._calls[event.call_id] = entry
        # Final-only starts no live row. With the activity page hooked, the
        # call still reaches it: the page records the concealed group.
        hidden = self.final_only
        to_page = self.on_tool_activity is not None
        has_live_sink = to_page or self.on_tool_event is not None
        if self.visual_thinking and has_live_sink and (not hidden or to_page):
            lead_blank = bool(
                self._emitted and not self._at_blank and self._last_kind != "tool"
            )
            closed_rows, opened_rows = render_tool_running(
                entry, width=self.row_width, style_for=self._style
            )
            closed = self._compose_with_lead(closed_rows, lead_blank=lead_blank)
            opened = self._compose_with_lead(opened_rows, lead_blank=lead_blank)
            if closed:
                if not hidden:
                    entry["live"] = True
                    entry["lead_blank"] = lead_blank
                    self._mark_written(closed)
                    self._last_kind = "tool"
                meta = self._activity_meta(entry)
                if meta is not None and self.on_tool_activity is not None:
                    self.on_tool_activity("start", event.call_id, closed, opened, meta)
                elif self.on_tool_event is not None and not hidden:
                    self.on_tool_event("start", event.call_id, closed, opened)

    def _steer_block(self, items: Any) -> None:
        """Show an in-progress marker in place of the regular user prefix."""
        texts = [item.text if isinstance(item, InboxItem) else str(item) for item in items]
        entries = [
            line for text in texts
            for line in self._user_entries(text, wrap_for_waiting=self.on_steer_row is not None)
        ]
        if self.on_steer_row is None:
            self._block("user", entries, force_blank=True)
            return
        waiting_entries = [
            line for text in texts for line in self._user_entries(text, waiting=True)
        ]
        message = self._compose("user", entries, force_blank=True)
        waiting = self._compose("user", waiting_entries, force_blank=True)
        if message:
            self._mark_written(message)
            self._last_kind = "user"
            self.on_steer_row(message, waiting)

    def _rolled_back_note(self, count: int, where: str) -> None:
        """Note how many injected steers rolled back with a failed/cancelled turn."""
        if count <= 0:
            return
        text = (
            f"note: {count} mid-turn steer(s) rolled back with {where};"
            " pending items kept."
        )
        self._block("note", [(row, "warning") for row in self._hang(text, 2)])

    def _record_file_diff(self, entry: dict[str, Any]) -> None:
        if entry.get("name") not in ("Edit", "Write"):
            return
        diff = resolve_diff(entry)
        if not isinstance(diff, dict):
            return
        data = data_dict(entry.get("envelope"))
        args = entry.get("arguments")
        path = str(
            (data.get("path") if data else None)
            or diff.get("path")
            or (args.get("file_path") if isinstance(args, dict) else None)
            or ""
        )
        if not path:
            return
        added = int(diff.get("added", 0) or 0)
        removed = int(diff.get("removed", 0) or 0)
        if added <= 0 and removed <= 0:
            return
        prev_added, prev_removed = self._file_diffs.get(path, (0, 0))
        self._file_diffs[path] = (prev_added + added, prev_removed + removed)

    def _finish_call(self, event: ToolCallFinished) -> None:
        entry = self._calls.get(event.call_id)
        if entry is None:
            return
        entry["finished"] = True
        entry["envelope"] = event.result if isinstance(event.result, dict) else None
        entry["display"] = event.display if isinstance(event.display, dict) else None
        if event.ok:
            self._record_file_diff(entry)
        # A row already live when final-only was enabled must still settle. A
        # call final-only hid never prints: what was cut short goes out as its
        # own row, the rest is only recorded (``concealed``) where a page can
        # keep it for the session history.
        hidden = self.final_only and not entry["live"]
        cut_short = hidden and is_tool_interrupted(entry["name"], event.ok, entry["envelope"])
        if hidden and not cut_short and not self._records_hidden_activity:
            return
        duration_ms = event.duration_ms
        if duration_ms is None and isinstance(entry.get("started_at"), float):
            elapsed = int((time.monotonic() - entry["started_at"]) * 1000)
            if elapsed >= DURATION_DISPLAY_MIN_MS:
                duration_ms = elapsed
        closed_rows, opened_rows = render_tool_finished(
            entry,
            ok=event.ok,
            error_code=event.error_code,
            duration_ms=duration_ms,
            width=self.row_width,
            style_for=self._style,
        )
        self._emit_tool_pair(
            call_id=event.call_id,
            kind="tool",
            closed_rows=closed_rows,
            opened_rows=opened_rows,
            live=bool(entry.get("live")),
            lead_blank=bool(entry.get("lead_blank")),
            # What was cut short prints on its own, as before.
            meta=None if cut_short else self._activity_meta(
                entry, ok=event.ok, error_code=event.error_code, duration_ms=duration_ms
            ),
            concealed=hidden and not cut_short,
        )

    def _abandon_calls(self) -> None:
        """Print or converge ``cancelled`` rows for calls that never finished."""
        for call_id, entry in self._calls.items():
            if entry["finished"]:
                continue
            entry["finished"] = True
            live = bool(entry.get("live"))
            hidden = self.final_only and not live
            if hidden and not self._records_hidden_activity:
                continue
            rows = render_tool_cancelled(entry, width=self.row_width, style_for=self._style)
            self._emit_tool_pair(
                call_id=call_id,
                kind="tool",
                closed_rows=rows,
                opened_rows=rows,
                live=live,
                lead_blank=bool(entry.get("lead_blank")),
                meta=self._activity_meta(
                    entry, ok=False, error_code="cancelled", duration_ms=None, cancelled=True
                ),
                concealed=hidden,
            )
        self._calls.clear()

    def _error_block(self, code: str, message: str, next_steps: Any) -> None:
        entries = [(row, "error") for row in self._hang(f"error[{code}]: {message}", 2)]
        for step in next_steps or ():
            rows = self._wrap(step, max(1, self.row_width - 8))
            entries.append(("  next: " + rows[0], "error"))
            entries.extend(("    " + row, "error") for row in rows[1:])
        self._block("error", entries)

    def _files_note(self, files: Any) -> None:
        """Render the turn's file-change summary as a left-railed block."""
        if not files:
            return
        closed_rows, opened_rows = render_files_changed(
            list(files),
            width=self.row_width,
            style_for=self._style,
            diff_stats=self._file_diffs,
        )
        if not closed_rows:
            return
        if closed_rows == opened_rows:
            self._block("files", closed_rows)
            return
        self._emit_tool_pair(
            call_id="",
            kind="files",
            closed_rows=closed_rows,
            opened_rows=opened_rows,
            live=False,
            lead_blank=False,
        )

    def _reset_calls(self) -> None:
        self._calls = {}
        self._file_diffs = {}
