"""Transcript widgets, streaming presentation and selection."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import Screen
from textual.widgets import Markdown, Static

from ...core.agent_loop import (
    TextDelta,
    ThinkingDelta,
    ToolCallFinished,
    ToolCallStarted,
    TurnCancelled,
    TurnEvent,
    TurnFailed,
    TurnFinished,
)

#: Fixed UTF-8 byte caps for one tool call's displayed arguments / result in
#: the expandable detail view; larger payloads are clipped with a marker.
TOOL_DETAIL_DISPLAY_BYTES = 4096
TOOL_RESULT_DISPLAY_BYTES = 4096

#: Marker appended by ``_clip_label`` when a display text was cut.
_TRUNCATED_MARKER = " …[truncated]"

#: Tool result keys rendered as a compact summary line (in this order).
_RESULT_SUMMARY_KEYS = ("path", "bytes", "start_line")


def _clip_utf8(text: str, budget: int) -> str:
    """Cut ``text`` to at most ``budget`` UTF-8 bytes on a character boundary."""
    used = 0
    out: list[str] = []
    for char in text:
        width = len(char.encode("utf-8"))
        if used + width > budget:
            break
        out.append(char)
        used += width
    return "".join(out)


def _clip_label(text: str, limit: int) -> str:
    """Clip ``text`` to ``limit`` bytes, marking the cut for the detail view."""
    clipped = _clip_utf8(text, limit)
    if clipped != text:
        return clipped + _TRUNCATED_MARKER
    return clipped


def _tool_result_summary(envelope: dict[str, Any]) -> str:
    """One-line summary of a tool result envelope for the detail view.

    Successful envelopes summarize their ``data`` fields (paths / bytes /
    lines / matches plus ``truncated`` and ``note``); failures surface the
    error code and model-readable message verbatim.
    """
    if envelope.get("ok") is True:
        data = envelope.get("data")
        parts = ["ok"]
        if isinstance(data, dict):
            for key in _RESULT_SUMMARY_KEYS:
                if key in data:
                    parts.append(f"{key}={data[key]}")
            if isinstance(data.get("lines"), list):
                parts.append(f"lines={len(data['lines'])}")
                first = next(
                    (
                        item.get("text")
                        for item in data["lines"]
                        if isinstance(item, dict) and isinstance(item.get("text"), str)
                    ),
                    None,
                )
                if first:
                    parts.append("first: " + _clip_utf8(first, 80))
            if isinstance(data.get("paths"), list):
                parts.append(f"paths={len(data['paths'])}")
                if data["paths"]:
                    parts.append("first: " + _clip_utf8(str(data["paths"][0]), 80))
            if isinstance(data.get("matches"), list):
                parts.append(f"matches={len(data['matches'])}")
                first = data["matches"][0] if data["matches"] else None
                if isinstance(first, dict):
                    text = f"{first.get('path')}:{first.get('line')} {first.get('text', '')}"
                    parts.append("first: " + _clip_utf8(text, 80))
            if data.get("truncated"):
                parts.append("truncated")
            if data.get("note"):
                parts.append(f"note: {data['note']}")
        else:
            # A size-bounded envelope carries the clipped JSON text of data.
            text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
            parts.append(_clip_utf8(text, 256))
        if envelope.get("truncated"):
            parts.append("truncated")
        if envelope.get("note"):
            parts.append(f"note: {envelope['note']}")
        return " ".join(str(part) for part in parts)
    error = envelope.get("error")
    error = error if isinstance(error, dict) else {}
    code = str(error.get("code", "unknown"))
    message = str(error.get("message", ""))
    return f"error[{code}]: {message}"


def _tool_detail_text(entry: dict[str, Any]) -> str:
    """Render one tool call's expandable detail from its recorded data.

    Input arguments and the result summary are clipped independently at the
    module byte caps; the data comes from the loop's tool events (the result
    envelope exactly as the model received it), never from the workspace.
    """
    name = str(entry.get("name", ""))
    arguments = entry.get("arguments")
    raw_args = entry.get("raw_args")
    if isinstance(arguments, dict):
        try:
            args_text = json.dumps(arguments, ensure_ascii=False, indent=2)
        except (TypeError, ValueError):
            args_text = str(arguments)
        args_line = f"args: {args_text}"
    elif isinstance(raw_args, str) and raw_args:
        args_line = f"args (invalid JSON): {raw_args}"
    else:
        args_line = "args: (unavailable)"
    lines = [f"tool: {name}", _clip_label(args_line, TOOL_DETAIL_DISPLAY_BYTES)]
    envelope = entry.get("envelope")
    if isinstance(envelope, dict):
        summary = _tool_result_summary(envelope)
    elif entry.get("finished"):
        summary = "(no result reported)"
    else:
        summary = "(running…)"
    lines.append(_clip_label(f"result: {summary}", TOOL_RESULT_DISPLAY_BYTES))
    return "\n".join(lines)


class _TurnState:
    """Widgets and presentation state for one submitted turn."""

    def __init__(self) -> None:
        self.container: Any = None  # the turn Vertical in the conversation
        self.markdown: Any = None  # answer Markdown of the current request
        self.text_parts: list[str] = []
        self.thinking: Any = None  # reasoning Static of the current request
        self.thinking_parts: list[str] = []
        self.pending_activity: dict[str, dict[str, Any]] = {}
        self.activities: dict[str, dict[str, Any]] = {}
        self.tool_total = 0
        self.tool_ok = 0
        self.tool_failed = 0
        self.final_reply: str | None = None
        self.terminal: str | None = None  # "failed" / "cancelled" when no reply
        self.terminal_code: str | None = None
        self.collapsed = False
        self.summary: Any = None


def _one_line(text: str) -> str:
    first, *rest = text.splitlines() or [""]
    return first[:60] + "…" if rest or len(first) > 60 else first


class ChatScreen(Screen):
    """Default screen with a stale-compositor guard for text selection.

    textual 8.2.8 rebuilds every ``Markdown.update()`` by removing all old
    paragraph blocks and mounting new ones; until the compositor refreshes
    its spatial map, that map still hands out the detached paragraphs.
    A ``MouseDown`` on one of them makes the upstream selection-start path
    dereference ``container.region`` on a ``None`` parent and crash the
    whole TUI with ``AttributeError`` (Textualize/textual#6643, unfixed in
    any released textual version). Filtering detached widgets out of the
    hit test makes such a click a no-op - matching how upstream already
    treats detached widgets in the drag-update and copy paths - while
    selection and copy on live widgets keep working unchanged.
    """

    BINDINGS = [
        Binding("escape", "focus_input", show=False),
    ]

    def get_widget_and_offset_at(self, x: int, y: int) -> tuple[Any, Any]:
        widget, offset = super().get_widget_and_offset_at(x, y)
        if widget is not None and not isinstance(widget, Screen) and not widget.is_attached:
            return None, None
        return widget, offset

    def action_focus_input(self) -> None:
        try:
            box = self.query_one("#input")
        except Exception:  # noqa: BLE001 - teardown races
            return
        if not box.has_focus:
            box.focus()


class ActivityRow(Static):
    """One tool call line (``→ Name ok``) with an expandable detail block.

    Clicking the row, or focusing it and pressing enter/space, toggles
    the detail block below it; the row text stays byte-identical to the
    pre-existing single-line activity contract.
    """

    can_focus = True

    BINDINGS = [
        Binding("enter", "toggle_detail", show=False),
        Binding("space", "toggle_detail", show=False),
    ]

    def __init__(self, name: str, toggle: Callable[[], None]) -> None:
        super().__init__(f"→ {name}", markup=False, classes="activity")
        self._toggle = toggle

    def action_toggle_detail(self) -> None:
        self._toggle()

    def on_click(self, _event: Any) -> None:
        self._toggle()


class TurnSummary(Static):
    """Collapsed finished-turn summary: reply preview plus tool stats.

    Visible only while the turn is collapsed (and outside final-only
    view); clicking it, or focusing it and pressing enter/space,
    restores the full turn content.
    """

    can_focus = True

    BINDINGS = [
        Binding("enter", "toggle_turn", show=False),
        Binding("space", "toggle_turn", show=False),
    ]

    def __init__(self, text: str, toggle: Callable[[], None]) -> None:
        super().__init__(text, markup=False, classes="turn-summary")
        self._toggle = toggle

    def action_toggle_turn(self) -> None:
        self._toggle()

    def on_click(self, _event: Any) -> None:
        self._toggle()


class ConversationView(VerticalScroll):
    """Scrollable transcript that reports whether the user is at the bottom."""

    def __init__(self, *args: Any, on_change: Callable[[], None], **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._on_change = on_change
        self.following = True
        self.unread = 0
        self.final_only = False
        self._turns_collapsed = False
        self._turns: list[_TurnState] = []
        self._active_turn: _TurnState | None = None

    @property
    def all_collapsed(self) -> bool:
        finished = [turn for turn in self._turns if turn is not self._active_turn]
        return bool(finished) and all(turn.collapsed for turn in finished)

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        self._set_follow(self.is_vertical_scroll_end)

    def begin_turn(self, text: str) -> None:
        turn = _TurnState()
        self._turns.append(turn)
        self._active_turn = turn
        turn.container = Vertical(classes="turn")
        self._post_to(self, turn.container)
        self._post_to(turn.container, Static(text, classes="user-msg", markup=False))

    async def show_event(self, event: TurnEvent) -> None:
        turn = self._active_turn
        if turn is None:
            return
        if isinstance(event, ThinkingDelta):
            await self._append_thinking(turn, event.text)
        elif isinstance(event, TextDelta):
            self._close_thinking(turn)
            await self._append_reply_text(turn, event.text)
        elif isinstance(event, ToolCallStarted):
            self._close_request_blocks(turn)
            self._post_activity(turn, event)
        elif isinstance(event, ToolCallFinished):
            self._finish_activity(turn, event)
        elif isinstance(event, TurnFinished):
            await self._show_reply(turn, event.reply)
            self._post_files_note(turn, event.created_files)
        elif isinstance(event, TurnFailed):
            turn.terminal = "failed"
            turn.terminal_code = event.code
            self._abandon_activity(turn, "cancelled")
            self._close_request_blocks(turn)
            self._render_error_block(turn, event.code, event.message, event.next_steps)
            self._post_files_note(turn, event.created_files)
        elif isinstance(event, TurnCancelled):
            turn.terminal = "cancelled"
            self._abandon_activity(turn, "cancelled")
            self._close_request_blocks(turn)
            self._post_turn_line(turn, "turn cancelled.", "note")
            self._post_files_note(turn, event.created_files)

    async def _show_reply(self, turn: _TurnState, reply: str) -> None:
        self._close_thinking(turn)
        turn.final_reply = reply
        markdown = turn.markdown
        if markdown is not None:
            await markdown.update(reply)
            turn.markdown = None
            turn.text_parts = []
        elif reply:
            await turn.container.mount(Markdown(reply, classes="assistant-msg"))
            self.call_after_refresh(self._scroll_after_post)

    def clear(self) -> None:
        self.remove_children()
        self._turns.clear()
        self._active_turn = None
        self.unread = 0

    def _post_to(self, container: Any, widget: Any) -> None:
        if not self.following:
            self.unread += 1
        container.mount(widget)
        self.call_after_refresh(self._scroll_after_post)

    def _post(self, widget: Static | Markdown) -> None:
        self._post_to(self, widget)

    def _scroll_after_post(self) -> None:
        if self.following:
            self.scroll_end(animate=False)
        self._on_change()

    def _set_follow(self, at_bottom: bool) -> None:
        self.following = at_bottom
        if at_bottom and self.unread:
            self.unread = 0
            self._on_change()

    def scroll_conversation(self, direction: str) -> None:
        view = self
        if direction == "page_up":
            view.scroll_page_up(animate=False)
        elif direction == "page_down":
            view.scroll_page_down(animate=False)
        else:  # "end"
            view.scroll_end(animate=False)

    def post_line(self, text: str, classes: str) -> Static:
        """Post a session-level line outside any turn block."""
        widget = Static(text, classes=classes, markup=False)
        self._post(widget)
        return widget

    def _post_turn_line(self, turn: _TurnState, text: str, classes: str) -> Static:
        """Post a line inside ``turn``; errors never hide, notes follow
        the turn's collapse / final-only visibility."""
        widget = Static(text, classes=classes, markup=False)
        if classes == "error":
            widget.display = True
        elif classes == "note":
            widget.display = (not turn.collapsed) or self.final_only
        self._post_to(turn.container, widget)
        return widget

    def _render_error_block(
        self, turn: _TurnState, code: str, message: str, next_steps: Any
    ) -> None:
        lines = [f"error[{code}]: {message}"]
        lines.extend(f"  next: {step}" for step in next_steps or ())
        self._post_turn_line(turn, "\n".join(lines), "error")

    def _post_files_note(self, turn: _TurnState, files: Any) -> None:
        if not files:
            return
        self._post_turn_line(turn, "files: " + ", ".join(files), "note")

    def _post_activity(self, turn: _TurnState, event: Any) -> None:
        """Mount one tool row plus its (collapsed) detail block.

        The row text is the compact single line; the detail block is
        filled on demand from the recorded arguments and result envelope.
        """
        row = ActivityRow(event.name, lambda: self.toggle_tool_detail(turn, event.call_id))
        row.display = not self.final_only
        detail = Static("", classes="tool-detail", markup=False)
        detail.expanded = False
        detail.display = False
        entry: dict[str, Any] = {
            "name": event.name,
            "row": row,
            "detail": detail,
            "arguments": getattr(event, "arguments", None),
            "raw_args": getattr(event, "raw_args", None),
            "envelope": None,
            "finished": False,
            "expanded": False,
        }
        turn.activities[event.call_id] = entry
        turn.pending_activity[event.call_id] = entry
        turn.tool_total += 1
        self._post_to(turn.container, row)
        self._post_to(turn.container, detail)
        self._on_change()

    def _finish_activity(self, turn: _TurnState, event: Any) -> None:
        entry = turn.pending_activity.pop(event.call_id, None)
        if entry is None:
            return
        name, row = entry["name"], entry["row"]
        if event.ok:
            row.update(f"→ {name} ok")
            turn.tool_ok += 1
        else:
            row.update(f"→ {name} failed ({event.error_code})")
            turn.tool_failed += 1
        entry["envelope"] = (
            event.result if isinstance(getattr(event, "result", None), dict) else None
        )
        entry["finished"] = True
        if entry["expanded"]:
            entry["detail"].update(_tool_detail_text(entry))
        self._on_change()

    def _abandon_activity(self, turn: _TurnState, label: str) -> None:
        """Mark calls that never finished (started-minus-finished shows
        up as the cancelled share of the turn summary)."""
        for entry in turn.pending_activity.values():
            entry["row"].update(f"→ {entry['name']} {label}")
            entry["finished"] = True
        turn.pending_activity.clear()

    # ---- turn view state -----------------------------------------------------

    def _process_visible(self, turn: _TurnState) -> bool:
        """Process blocks (thinking / interim text / tool rows / details)
        show only in expanded turns outside final-only view."""
        return not turn.collapsed and not self.final_only

    def _apply_turn_visibility(self, turn: _TurnState) -> None:
        """Recompute every widget's visibility for collapse / final-only."""
        if turn.container is None:
            return
        show_process = self._process_visible(turn)
        show_outcome = (not turn.collapsed) or self.final_only
        show_summary = turn.collapsed and not self.final_only
        for widget in turn.container.children:
            classes = set(widget.classes)
            if classes & {"thinking", "assistant-interim", "activity"}:
                widget.display = show_process
            elif "tool-detail" in classes:
                widget.display = show_process and bool(getattr(widget, "expanded", False))
            elif classes & {"assistant-msg", "note"}:
                widget.display = show_outcome
            elif "turn-summary" in classes:
                widget.display = show_summary
            # ".user-msg" and ".error" always stay visible

    def _turn_summary_text(self, turn: _TurnState) -> str:
        if turn.final_reply is not None:
            preview = _one_line(turn.final_reply) or "(empty reply)"
        elif turn.terminal == "failed":
            preview = f"failed ({turn.terminal_code})" if turn.terminal_code else "failed"
        else:
            preview = "cancelled"
        total = turn.tool_total
        if total == 0:
            stats = "0 tools"
        else:
            bits = []
            if turn.tool_ok:
                bits.append(f"{turn.tool_ok} ok")
            if turn.tool_failed:
                bits.append(f"{turn.tool_failed} failed")
            abandoned = total - turn.tool_ok - turn.tool_failed
            if abandoned:
                bits.append(f"{abandoned} cancelled")
            label = "tool" if total == 1 else "tools"
            stats = f"{total} {label} ({', '.join(bits)})" if bits else f"{total} {label}"
        return f"▸ {preview} · {stats}"

    def finish_turn(self) -> None:
        """Finish the displayed turn before the coordinator starts another."""
        turn = self._active_turn
        if turn is None:
            return
        self._active_turn = None
        self._abandon_activity(turn, "cancelled")
        summary = TurnSummary(
            self._turn_summary_text(turn), lambda: self.toggle_turn_collapsed(turn)
        )
        summary.display = turn.collapsed and not self.final_only
        turn.summary = summary
        if turn.container.is_attached:
            self._post_to(turn.container, summary)

    # ---- view toggles -----------------------------------------------------------

    def toggle_completed_turns(self) -> None:
        """ctrl+o: collapse every finished turn, or expand them all.

        The running turn (if any) always stays fully expanded; a turn
        expanded or collapsed individually keeps its own state until the
        next ctrl+o flip.
        """
        finished = [turn for turn in self._turns if turn is not self._active_turn]
        if not finished:
            return
        self._turns_collapsed = not self._turns_collapsed
        for turn in finished:
            turn.collapsed = self._turns_collapsed
            self._apply_turn_visibility(turn)
        self._on_change()

    def toggle_turn_collapsed(self, turn: _TurnState) -> None:
        """Click / enter / space on one finished turn's summary block."""
        if turn is self._active_turn:
            return
        turn.collapsed = not turn.collapsed
        self._apply_turn_visibility(turn)
        self._on_change()

    def toggle_final_only(self) -> None:
        """ctrl+t or /view: switch full process and final-only views."""
        self.final_only = not self.final_only
        for turn in self._turns:
            self._apply_turn_visibility(turn)
        self._on_change()

    def toggle_tool_detail(self, turn: _TurnState, call_id: str) -> None:
        """Expand or collapse one tool call's args / result detail."""
        entry = turn.activities.get(call_id)
        if entry is None:
            return
        entry["expanded"] = not entry["expanded"]
        detail = entry["detail"]
        detail.expanded = entry["expanded"]
        if entry["expanded"]:
            detail.update(_tool_detail_text(entry))
        detail.display = entry["expanded"] and self._process_visible(turn)

    # ---- streaming turn blocks -----------------------------------------------

    async def _append_thinking(self, turn: _TurnState, text: str) -> None:
        """Stream one reasoning delta into the request's thinking block."""
        block = turn.thinking
        if block is None:
            block = Static("", classes="thinking", markup=False)
            block.display = self._process_visible(turn)
            turn.thinking = block
            await turn.container.mount(block)
            self.call_after_refresh(self._scroll_after_post)
        turn.thinking_parts.append(text)
        block.update("".join(turn.thinking_parts))

    def _close_thinking(self, turn: _TurnState) -> None:
        turn.thinking = None
        turn.thinking_parts = []

    async def _append_reply_text(self, turn: _TurnState, text: str) -> None:
        """Stream one answer delta into the request's Markdown block."""
        markdown = turn.markdown
        if markdown is None:
            markdown = Markdown("", classes="assistant-msg")
            markdown.display = True  # the final answer shows in every view
            turn.markdown = markdown
            await turn.container.mount(markdown)
            self.call_after_refresh(self._scroll_after_post)
        turn.text_parts.append(text)
        await markdown.update("".join(turn.text_parts))

    def _close_request_blocks(self, turn: _TurnState) -> None:
        """The request moved on to tools or ended unfinished: demote its
        streamed text to interim process content and close thinking."""
        self._close_thinking(turn)
        markdown = turn.markdown
        if markdown is not None:
            markdown.remove_class("assistant-msg")
            markdown.add_class("assistant-interim")
            markdown.display = self._process_visible(turn)
            turn.markdown = None
        turn.text_parts = []
