"""An inline attachment with its own input, transcript and subscription."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import aclosing
from pathlib import Path
from typing import Any

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Static

from ...core import agent_events as events
from ...core import agent_live as live
from ...core.agent_images import images_of
from ...core.agent_input_history import append_input_history, load_input_history
from ...core.agent_session_store import SessionStore
from ...core.agent_tools import FileChange
from ...core.errors import SnowError
from .commands import CHAT_COMMANDS
from .inline_card import InlineCardScreen
from .input import ChatInput
from .pickers import HistorySearchScreen
from .session_picker import SessionPickerScreen
from .transcript import TranscriptWriter
from .turn_tail import TurnTail

_DISPLAY = {
    cls.__name__: cls
    for cls in (
        events.TextDelta,
        events.ThinkingDelta,
        events.ThinkingEnded,
        events.ToolCallStarted,
        events.ToolCallFinished,
        events.TransportRetry,
        events.CompactionProgress,
    )
}


class BackgroundExitScreen(InlineCardScreen):
    """Confirm leaving a running session in the background or stopping it."""

    BINDINGS = [
        Binding("y,Y,enter", "background", "Run in background & exit", priority=True),
        Binding("escape,n,N", "cancel", "Cancel", priority=True),
    ]

    def __init__(self, cancel_exit_window: Callable[[], None]) -> None:
        super().__init__(cancel_exit_window)

    def compose(self) -> ComposeResult:
        with Vertical(id="background-exit", classes="inline-card"):
            yield Static("Task still running", classes="card-title", markup=False)
            yield Static(
                "This session can keep running in the background. "
                "Return anytime with /resume.",
                id="background-exit-notice",
                classes="card-hint",
                markup=False,
            )
            yield Static(
                "y run in background & exit · ctrl+c stop & exit · esc cancel",
                classes="card-hint",
                markup=False,
            )

    def action_background(self) -> None:
        self.dismiss("background")

    def action_stop_and_exit(self) -> None:
        self.dismiss("stop")

    def action_cancel(self) -> None:
        self.dismiss("cancel")


class LiveScreen(ModalScreen[Any]):
    """Keep the original chat mounted and processing its own events underneath."""

    CSS = """
    LiveScreen { height: auto; background: ansi_default; scrollbar-size: 0 0; }
    #live-state { height: 1; color: $text-muted; text-wrap: nowrap; }
    """
    resetting_viewport = False
    request_paused = False
    can_background_exit = True

    def __init__(self, parent: Any, connection: live.Attachment):
        super().__init__()
        self.chat = parent
        self.connection = connection
        self.menu = Static("", id="command-menu", markup=False)
        self.editor = ChatInput(self, self.menu, id="input")
        self.status_line = Static("", id="live-state", markup=False)
        self.tail = TurnTail(
            parent.print_visible, self.budget, parent._theme_style, parent._sync_cursor
        )
        self.writer = TranscriptWriter(self.tail.emit, palette=parent._transcript_palette())
        self.tail.attach(self.writer)
        self.writer.on_thinking = self.tail.handle_thinking
        self.writer.on_tool_activity = self.tail.handle_tool_activity
        self.writer.on_tool_event = self.tail.handle_tool_event
        self.writer.on_activity_settle = self.tail.settle_activity
        self.reader: asyncio.Task | None = None
        self.turn_running = False

    def compose(self) -> ComposeResult:
        yield self.tail
        yield self.menu
        with Horizontal(id="composer"):
            yield Static("❯", id="input-prompt", markup=False)
            yield self.editor
        yield self.status_line

    def budget(self) -> int:
        return max(
            1,
            self.app.size.height
            - self.editor.size.height
            - 2
            - (self.menu.size.height if self.menu.display else 0),
        )

    def fit_page(self) -> None:
        self.tail.fit()

    def on_resize(self) -> None:
        self.writer.width = max(1, self.app.size.width)

    def on_mount(self) -> None:
        self.writer.visual_thinking = not self.app.is_headless
        self.on_resize()
        self.editor.focus()
        self.start(self.connection)

    def start(self, connection: live.Attachment) -> None:
        self.connection = connection
        snap = connection.snapshot
        self.editor.load_history(load_input_history(Path(snap["cwd"])))
        self.update_state(snap)
        self.reader = asyncio.create_task(self.follow(connection))

    def update_state(self, data: dict) -> None:
        self.turn_running = data["live"] in ("running", "waiting", "background")
        parts = [self.connection.sid, data["live"], data.get("tool"), data["model_id"]]
        if data["queued"]:
            parts.insert(2, f"{data['queued']} queued")
        hint = "ctrl+c stop · ctrl+d background" if self.turn_running else "ctrl+d exit"
        self.status_line.update(" · ".join(filter(None, parts)) + f" · {hint}")

    async def follow(self, connection: live.Attachment) -> None:
        snap = connection.snapshot
        count = snap["turn_count"]
        try:
            turns = ()
            if count:
                saved = SessionStore().load_session(connection.sid, include_turns=True)
                turns = saved.turns[:count]
            self.writer.replay_session(
                connection.sid,
                turns,
                total_turns=count,
                model_id=snap["model_id"],
                divider=f"Resumed {connection.sid} · {snap['cwd']}",
            )
            if snap["truncated"]:
                self.paste_notice("Showing the most recent part of this long turn.")
            async with aclosing(connection.events()) as stream:
                async for data in stream:
                    if self.connection is not connection:
                        return
                    await self.present(data)
        except SnowError as exc:
            connection.close()
            self.writer.finish_turn()
            self.paste_notice(exc.message)
            self.status_line.update("Disconnected · ctrl+d exit")
            self.turn_running = False

    async def present(self, data: dict) -> None:
        kind = data.pop("type")
        data.pop("seq", None)
        if kind == "state":
            self.update_state(data)
        elif kind == "start":
            self.writer.begin_turn(data["text"] or "Background update")
        elif kind in _DISPLAY:
            await self.writer.show_event(_DISPLAY[kind](**data))
        elif kind == "finished":
            files = tuple(FileChange(**item) for item in data["files"])
            await self.writer.show_event(events.TurnFinished(data["reply"], files))
        elif kind == "failed":
            await self.writer.show_event(events.TurnFailed(data["code"], data["message"], (), ()))
        elif kind == "cancelled":
            await self.writer.show_event(events.TurnCancelled(()))
        elif kind == "steer":
            for text in data["texts"]:
                self.writer.post_line(f"Steer · {text}", "note")
        elif kind == "note":
            self.paste_notice(data["message"])
        elif kind == "end":
            self.writer.finish_turn()

    def disconnect(self) -> None:
        if self.reader:
            self.reader.cancel()
            self.reader = None
        self.connection.close()

    def on_unmount(self) -> None:
        self.disconnect()

    def _leave(self, result: Any = "exit", *, stop: bool = False) -> None:
        if stop:
            self.control("stop")
        self.disconnect()
        self.writer.finish_turn()
        self.tail.flush()
        self.dismiss(result)

    def _on_exit_choice(self, choice: Any) -> None:
        if choice == "background":
            self._leave("exit", stop=False)
        elif choice == "stop":
            self._leave("exit", stop=True)
        else:
            self.editor.focus()

    def request_exit(self) -> None:
        if self.turn_running:
            self.app.push_screen(
                BackgroundExitScreen(self.cancel_exit_window),
                self._on_exit_choice,
            )
            return
        self._leave("exit", stop=False)

    def control(self, op: str, **fields: Any) -> bool:
        try:
            live.request(self.connection.sid, op, **fields)
            return True
        except SnowError as exc:
            self.paste_notice(exc.message)
            return False

    def handle_ctrl_c(self) -> None:
        if self.turn_running:
            self.control("stop")
        else:
            self._leave("exit", stop=False)

    def cancel_exit_window(self) -> None:
        self.chat.cancel_exit_window()

    def submit_message(self, text: str, *, steer: bool = False) -> None:
        if images_of(text):
            self.editor.set_draft(text)
            self.paste_notice("Attached chats accept text only.")
        elif not self.control("send", text=text, steer=steer):
            self.editor.set_draft(text)

    submit_queue = submit_message

    def promote_queued(self) -> bool:
        return self.control("promote")

    def resume_queue(self) -> None:
        self.promote_queued()

    def recall_queued(self) -> None:
        return None

    def record_input_history(self, text: str) -> None:
        append_input_history(Path(self.connection.snapshot["cwd"]), text)

    def open_history_search(self) -> None:
        self.app.push_screen(
            HistorySearchScreen(self.editor.draft_history, self.cancel_exit_window),
            lambda text: self.editor.set_draft(text) if text else None,
        )

    def paste_notice(self, message: str) -> None:
        self.writer.post_line(message, "note")

    def toggle_mode(self) -> None:
        self.paste_notice("Attached chats use Auto mode.")

    def toggle_tool_detail(self) -> None:
        self.writer.tool_detail = not self.writer.tool_detail
        if self.tail.has_expandable_history():
            prefix = self.tail.redraw_for_detail()
            if prefix:
                self.chat.print_visible(prefix)

    def toggle_final_only(self) -> None:
        self.writer.final_only = not self.writer.final_only
        self.paste_notice("Final only" if self.writer.final_only else "All output")

    def open_key_help(self) -> None:
        self.paste_notice(
            "Enter queues · /steer TEXT · ctrl+c stops · "
            "ctrl+d or /exit leaves (y to keep running in background) · "
            "/resume switches sessions"
        )

    def slash_candidates(self) -> list[dict[str, str]]:
        return [
            c
            for c in CHAT_COMMANDS
            if c["name"]
            in (
                "/resume",
                "/sessions",
                "/new",
                "/clear",
                "/exit",
                "/quit",
                "/retry",
                "/queue",
                "/steer",
                "/help",
                "/view",
            )
        ]

    def _open_session_picker(self, *, all_workspaces: bool = False) -> None:
        cwd = None if all_workspaces else self.connection.snapshot["cwd"]
        try:
            sessions = self.chat._session_commands.collect_sessions(
                cwd=cwd, include_buddies=not all_workspaces
            )
        except SnowError as exc:
            self.paste_notice(exc.message)
            return
        if not sessions:
            self.paste_notice("No live or saved sessions found.")
            return
        self.app.push_screen(
            SessionPickerScreen(sessions, self.connection.sid, self.cancel_exit_window),
            self.switch,
        )

    def execute_command(self, text: str) -> None:
        name, _, arg = text.partition(" ")
        self.editor.set_draft("")
        if images_of(text):
            self.paste_notice("Attached chats accept text only.")
        elif name in ("/exit", "/quit"):
            self.request_exit()
        elif name in ("/new", "/clear"):
            self._leave("new", stop=False)
        elif name == "/retry" and arg.strip() in ("", "cancel"):
            self.control("retry", cancel=arg.strip() == "cancel")
        elif name in ("/queue", "/steer") and arg.strip():
            self.submit_message(arg.strip(), steer=name == "/steer")
        elif name in ("/sessions", "/resume"):
            stripped = arg.strip()
            if not stripped or stripped.lower() == "all":
                self._open_session_picker(all_workspaces=stripped.lower() == "all")
            else:
                self.switch(stripped)
        elif name == "/view":
            self.toggle_final_only()
        else:
            self.open_key_help()

    def switch(self, sid: str | None) -> None:
        self.editor.focus()
        if not sid or sid == self.connection.sid:
            return
        try:
            if sid.startswith("s-") and live.status(sid):
                connection = live.Attachment(sid)
                self.disconnect()
                self.writer.finish_turn()
                self.tail.flush()
                self.tail.clear_history()
                self.writer.reset_screen()
                self.start(connection)
                return
        except SnowError as exc:
            self.paste_notice(exc.message)
            return
        # Target is a saved (or buddy) session: leave this live session running
        # in the background and hand off to the main chat to resume it.
        self._leave(("resume", sid), stop=False)
