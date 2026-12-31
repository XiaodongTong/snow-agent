"""Draft editing, slash completion and input history recall."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Protocol

from rich.text import Text
from textual import events
from textual.binding import Binding
from textual.widgets import Static, TextArea

from ...core.agent_images import images_of, prompt_slice
from ...core.agent_input_history import INPUT_HISTORY_LIMIT
from .clipboard import ClipboardError, read_image, read_terminal_image, terminal_image_path
from .commands import CHAT_COMMANDS, side_command
from .image_input import ImageTextArea
from .palette import SNOW_COLORS

#: Input height range in display rows: compact when empty, capped growth.
_INPUT_MIN_HEIGHT = 1
_INPUT_MAX_HEIGHT = 8
_MENU_MIN_ROWS = 5
#: Widest command column the slash menu pads to. A longer entry (a long
#: skill name) is printed unpadded instead of squeezing every description.
_MENU_COMMAND_WIDTH = 24


class ChatInputActions(Protocol):
    """Actions routed by the chat host, including session and modal requests."""

    @property
    def turn_running(self) -> bool: ...
    @property
    def request_paused(self) -> bool: ...
    @property
    def resetting_viewport(self) -> bool: ...
    def cancel_exit_window(self) -> None: ...
    def handle_ctrl_c(self) -> None: ...
    def request_exit(self) -> None: ...
    def open_history_search(self) -> None: ...
    def open_key_help(self) -> None: ...
    def toggle_tool_detail(self) -> None: ...
    def toggle_final_only(self) -> None: ...
    def toggle_mode(self) -> None: ...
    def paste_notice(self, message: str) -> None: ...
    def fit_page(self) -> None: ...
    def slash_candidates(self) -> list[dict[str, str]]: ...
    def execute_command(self, text: str) -> None: ...
    def submit_message(self, text: str) -> None: ...
    def submit_queue(self, text: str) -> None: ...
    def record_input_history(self, text: str) -> None: ...
    def promote_queued(self) -> bool: ...
    def recall_queued(self) -> str | None: ...
    def resume_queue(self) -> None: ...


class ChatInput(ImageTextArea):
    """The chat draft editor.

    Enter submits, shift+enter, ctrl+j and alt+enter insert a newline, and
    the app layer decides between send, queue and commands. All routing
    happens in ``_on_key`` so the widget's default bindings (copy on
    ctrl+c, redo on ctrl+y, escape focus moves) never swallow chat keys. A
    terminal paste inserts text or a temporary image attachment and can
    never trigger a submit by itself.

    The slash menu lists the system commands plus the discovered skills as
    ``/{skill-name}``; the host supplies both (``slash_candidates``) each
    time the menu opens, so skills created or removed mid-session show up.
    """

    BINDINGS = [
        # enter/newline are universal chat gestures: routed in _on_key, kept
        # out of any footer; the bindings stay for direct action dispatch.
        Binding("enter", "submit", "Send", show=False),
        Binding("shift+enter", "newline", "Newline", show=False),
        Binding("ctrl+r", "history_search", "History", show=False),
        Binding("ctrl+o", "toggle_tool_detail", "Tool detail", show=False),
        Binding("ctrl+t", "toggle_view", "Final", show=False),
        Binding("question_mark", "open_help", "Help", show=False),
        Binding("alt+b", "cursor_word_left", show=False),
        Binding("alt+f", "cursor_word_right", show=False),
    ]

    def __init__(self, actions: ChatInputActions, menu: Static, **kwargs: Any) -> None:
        kwargs.setdefault("placeholder", "Message Snow…")
        super().__init__("", **kwargs)
        # A steady cursor: the blink timer repainted the live region twice a
        # second while idle, and every inline frame passes through the
        # region's top-left - where a terminal draws the IME composition.
        self.cursor_blink = False
        self._actions = actions
        self._menu = menu
        self.menu_open = False
        self._candidates: tuple[dict[str, str], ...] = CHAT_COMMANDS
        self._matches: list[dict[str, str]] = []
        self._menu_navigated = False
        self._menu_index = 0
        self._menu_start = 0
        self._image_number = 0
        self.draft_history: list[str] = []
        self._hist_pos: int | None = None
        self._hist_draft = ""
        self._last_kill: str = ""
        self._height_lines: int = 0  # forces the first height write

    def on_resize(self, event: Any) -> None:
        # TextArea rewraps during resize. Measure the new document after layout.
        self.call_after_refresh(self._refresh_height)

    def on_mount(self) -> None:
        self._refresh_height()

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        if event.text_area is self:
            self._refresh_height()
            self.sync_menu()
            self.refresh_bindings()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action == "open_help":
            return self.text == ""
        return super().check_action(action, parameters)

    # ---- height ------------------------------------------------------------

    def _max_input_lines(self) -> int:
        try:
            height = int(self.app.size.height)
        except Exception:  # noqa: BLE001
            return _INPUT_MAX_HEIGHT
        if height > 0 and height <= 18:
            return max(3, height // 3)
        return _INPUT_MAX_HEIGHT

    def _refresh_height(self) -> None:
        try:
            lines = self.wrapped_document.height
        except Exception:  # noqa: BLE001 - before the first layout pass
            lines = self.document.line_count
        lines = max(_INPUT_MIN_HEIGHT, min(self._max_input_lines(), lines))
        if lines != self._height_lines:
            self._height_lines = lines
            self.styles.height = lines
            self._actions.fit_page()

    # ---- editing helpers ---------------------------------------------------

    def _line_ends_with_continuation(self) -> bool:
        row = self.cursor_location[0]
        return self.document.get_line(row).endswith("\\")

    def _strip_continuation_and_newline(self) -> None:
        row, _column = self.cursor_location
        line = self.document.get_line(row)
        self.delete((row, len(line) - 1), (row, len(line)))
        self.insert("\n")

    def _capture_kill(self, key: str) -> None:
        """Record the text the upcoming delete binding will remove."""
        if self.selected_text:
            self._last_kill = self.draft_range(*self.selection)
            return
        cursor = self.cursor_location
        if key == "ctrl+w":
            target = self.get_cursor_word_left_location()
        elif key == "ctrl+u":
            target = (cursor[0], 0)
        else:  # ctrl+k: to line end, or the newline when at the line end
            line = self.document.get_line(cursor[0])
            if cursor[1] < len(line):
                target = (cursor[0], len(line))
            elif cursor[0] < self.document.line_count - 1:
                self._last_kill = "\n"
                return
            else:
                return
        if target is None:
            return
        start, end = sorted((target, cursor))
        if start != end:
            self._last_kill = self.draft_range(start, end)

    def _yank(self) -> None:
        if self._last_kill:
            self.insert(self._last_kill)

    # ---- display-line geometry (wrap-aware up/down boundaries) ----------

    def _display_row(self) -> int:
        try:
            return self.wrapped_document.location_to_offset(self.cursor_location).y
        except Exception:  # noqa: BLE001 - before the first layout pass
            return self.cursor_location[0]

    def _at_first_display_row(self) -> bool:
        return self._display_row() == 0

    def _at_last_display_row(self) -> bool:
        try:
            total = self.wrapped_document.height
        except Exception:  # noqa: BLE001 - before the first layout pass
            total = self.document.line_count
        return self._display_row() >= total - 1

    async def _on_paste(self, event: events.Paste) -> None:
        path = terminal_image_path(event.text)
        if path is None or self.read_only:
            return  # TextArea handles ordinary text, including multiline pastes.
        event.stop()
        event.prevent_default()
        self._actions.cancel_exit_window()
        await self._paste_image(path)

    async def _paste_image(self, path: Path | None = None) -> None:
        number = self._image_number + 1
        try:
            if path is None:
                image = await asyncio.to_thread(read_image, number)
            else:
                image = await asyncio.to_thread(read_terminal_image, number, path)
        except ClipboardError as err:
            self._actions.paste_notice(str(err))
            return
        if image is not None:
            self._image_number = image.number
            self.insert_image(image)
        elif self.app.clipboard:
            self.action_paste()
        else:
            self._actions.paste_notice("No image on the clipboard. Use terminal paste for text.")

    # ---- key routing ---------------------------------------------------------

    async def _on_key(self, event: Any) -> None:
        """Route chat keys before any binding and before TextArea's insert.

        Textual dispatches ``_on_key`` handlers for every class in the
        MRO until ``prevent_default``: a handled key here stops and
        prevents, so TextArea's insertion logic (enter → newline,
        escape → focus move) and the widget bindings (ctrl+c → copy,
        ctrl+y → redo) never see it. Unhandled keys fall through to
        TextArea's own handling via the dispatcher - do not call
        ``super()._on_key`` here or characters insert twice.
        """
        actions = self._actions
        key = event.key
        if key != "ctrl+c":
            # any other operation cancels the double-ctrl+c exit window
            actions.cancel_exit_window()
        handled = True
        if key == "enter":
            # Defensive guard: if an extended-key enter event still carries
            # printable IME text, insert it instead of submitting.
            if (
                event.is_printable
                and isinstance(event.character, str)
                and event.character not in ("\r", "\n")
            ):
                self.insert(event.character)
            elif self._line_ends_with_continuation():
                self._strip_continuation_and_newline()
            else:
                self.handle_enter()
        elif key in ("shift+enter", "alt+enter", "ctrl+j"):
            # Ctrl+J reaches the application as the same byte over SSH and
            # through tmux without extended keys, where Shift+Enter degrades
            # to a plain Enter.
            self.insert("\n")
        elif key in ("ctrl+v", "super+v", "meta+v"):
            await self._paste_image()
        elif key == "ctrl+c":
            actions.handle_ctrl_c()
        elif key == "escape":
            self.close_menu()
        elif key == "ctrl+d":
            if not self.text and (
                not actions.turn_running or getattr(actions, "can_background_exit", False)
            ):
                actions.request_exit()
            else:
                handled = False  # default delete-right
        elif key == "ctrl+r":
            if not actions.resetting_viewport:
                actions.open_history_search()
        elif key in ("ctrl+n", "ctrl+enter"):
            self.handle_queue_submit()
        elif key == "ctrl+p":
            actions.promote_queued()
        elif key == "ctrl+o":
            actions.toggle_tool_detail()
        elif key == "ctrl+t":
            actions.toggle_final_only()
        elif key == "shift+tab":
            actions.toggle_mode()
        elif key == "up":
            self.handle_input_up()
        elif key == "down":
            self.handle_input_down()
        elif key in ("pageup", "pagedown", "ctrl+end"):
            # printed transcript lines are immutable and the terminal's own
            # scrollback handles history: these fall through to the TextArea's
            # cursor movement
            handled = False
        elif key == "tab":
            handled = self.handle_input_tab()
        elif key == "ctrl+y":
            self._yank()
        elif key in ("ctrl+w", "ctrl+u", "ctrl+k"):
            self._capture_kill(key)
            if self.images and not self.selection.is_empty:
                self.delete(*self.selection, maintain_selection_offset=False)
            else:
                handled = False  # the widget's delete binding performs it
        elif key in ("ctrl+underscore", "ctrl+z"):
            self.action_undo()
        elif key == "question_mark":
            if self.text == "":
                actions.open_key_help()
            else:
                handled = False  # plain character
        else:
            handled = False
        if handled:
            event.stop()
            event.prevent_default()

    # display actions: routing happens in _on_key, these keep the footer
    # honest and stay correct if a binding ever fires directly.
    def action_submit(self) -> None:
        self.handle_enter()

    def action_newline(self) -> None:
        self.insert("\n")

    def action_history_search(self) -> None:
        self._actions.open_history_search()

    def action_toggle_tool_detail(self) -> None:
        self._actions.toggle_tool_detail()

    def action_toggle_view(self) -> None:
        self._actions.toggle_final_only()

    def action_open_help(self) -> None:
        if self.text == "":
            self._actions.open_key_help()

    def handle_enter(self) -> None:
        """Interpret the draft and hand a command or message to the host.

        A draft queues behind an active or paused model request. A second
        enter with an empty draft can promote that message to steer.
        """
        self._actions.cancel_exit_window()
        if self._actions.resetting_viewport and self.text.strip() != "/exit":
            return
        if self.menu_open:
            self._menu_confirm()
            return
        text = self.draft
        if not text.strip():
            self._actions.resume_queue()
            return
        if text.startswith("\\") and "\n" not in text:
            text = prompt_slice(text, 1)  # escaped command or other literal text
        elif side_command(text) or (text.startswith("/") and "\n" not in text):
            self._actions.execute_command(text)
            return
        self.record_history(text)
        self.set_draft("")
        if self._actions.turn_running or self._actions.request_paused:
            self._actions.submit_queue(text)
        else:
            self._actions.submit_message(text)

    def handle_queue_submit(self) -> None:
        """ctrl+n: submit the draft to the queue channel, never mid-turn.

        A single-line '/' draft is still executed as a command (queueing
        '/exit' would be a trap); only ordinary text - including escaped
        '\\' drafts - lands in the queue. A paused inbox stays paused.
        """
        self._actions.cancel_exit_window()
        if self._actions.resetting_viewport and self.text.strip() != "/exit":
            return
        if self.menu_open:
            self.close_menu()
        text = self.draft
        if not text.strip():
            return
        if side_command(text) or (text.startswith("/") and "\n" not in text):
            self._actions.execute_command(text)
            return
        if text.startswith("\\") and "\n" not in text:
            text = prompt_slice(text, 1)  # escaped command or other literal text
        self.record_history(text)
        self.set_draft("")
        self._actions.submit_queue(text)

    def set_draft(self, text: str) -> None:
        self.text = text
        self.move_cursor(self.document.end)
        self._refresh_height()

    def record_history(self, text: str) -> None:
        """Keep a sent or cleared draft for recall; new entries also go to disk."""
        if text and (
            not self.draft_history or self.draft_history[-1] != text
            or images_of(self.draft_history[-1]) != images_of(text)
        ):
            self.draft_history.append(text)
            del self.draft_history[:-INPUT_HISTORY_LIMIT]
            self._actions.record_input_history(text)

    def load_history(self, texts: Sequence[str]) -> None:
        """Replace the recallable drafts, as when the workspace changes."""
        self.draft_history = list(texts)
        self.reset_recall()

    def reset_recall(self) -> None:
        self._hist_pos = None

    def sync_menu(self) -> None:
        self._menu_navigated = False
        text = self.text
        active = text.startswith("/") and not text.startswith("\\") and "\n" not in text
        if not active or self.images or (side_command(text) and any(c.isspace() for c in text)):
            self.close_menu()
            return
        token = text.split(" ", 1)[0]
        if not self.menu_open:
            # Re-read on every open: skills change on disk while a session runs.
            self._candidates = tuple(self._actions.slash_candidates())
        # Keep prefix matches first. Only skills (no system action) also
        # match a fragment anywhere in the name, e.g. /com → /s-commit.
        fragment = token[1:]
        matches = []
        partial_skills = []
        for cmd in self._candidates:
            if cmd["name"].startswith(token):
                matches.append(cmd)
            elif "action" not in cmd and fragment in cmd["name"][1:]:
                partial_skills.append(cmd)
        matches.extend(partial_skills)
        if not matches:
            self.close_menu()
            return
        self._matches = matches
        if self._menu_index >= len(matches):
            self._menu_index = 0
        self._render_menu()

    def resize_menu(self) -> None:
        if not self.menu_open:
            return
        if self._menu.region.height != min(len(self._matches), self._menu_rows()):
            self._render_menu()

    def _menu_rows(self) -> int:
        # Use spare terminal rows without pushing the conversation into
        # scrollback just to show more completions.
        remaining = self.app.size.height
        conversation = 0
        for widget in self.screen.displayed_children:
            if widget.id == "turn-tail":
                conversation = widget.region.height
            elif widget is not self._menu:
                remaining -= widget.region.height
        return max(1, min(remaining, max(_MENU_MIN_ROWS, remaining - conversation)))

    def _render_menu(self) -> None:
        menu = self._menu
        count = len(self._matches)
        rows = self._menu_rows()
        clipped = count > rows and rows > 1
        visible = min(count, rows - int(clipped))
        start = min(self._menu_start, self._menu_index, count - visible)
        start = max(start, self._menu_index - visible + 1)
        self._menu_start = start
        end = start + visible
        command_width = min(
            _MENU_COMMAND_WIDTH, max(len(cmd["usage"]) for cmd in self._candidates)
        )
        content = Text()
        for index in range(start, end):
            if index > start:
                content.append("\n")
            cmd = self._matches[index]
            selected = index == self._menu_index
            cmd_style = f"bold {SNOW_COLORS['accent']}" if selected else SNOW_COLORS["tool"]
            desc_style = "" if selected else SNOW_COLORS["note"]
            content.append("› " if selected else "  ", style=cmd_style)
            content.append(f"{cmd['usage']:<{command_width}}  ", style=cmd_style)
            content.append(cmd["description"], style=desc_style)
        if clipped:
            content.append(f"\n  {start + 1}–{end} of {count}", style=SNOW_COLORS["detail"])
        menu.update(content)
        menu.styles.height = visible + int(clipped)
        menu.display = True
        self.menu_open = True
        self._actions.fit_page()

    def close_menu(self) -> None:
        if not self.menu_open:
            return
        self.menu_open = False
        self._menu_index = 0
        self._menu_start = 0
        menu = self._menu
        menu.display = False
        self._actions.fit_page()

    def _menu_move(self, delta: int) -> None:
        if not self._matches:
            return
        count = len(self._matches)
        self._menu_index = (self._menu_index + delta) % count
        self._menu_navigated = True
        self._render_menu()

    def _menu_completion(self, cmd: dict[str, str]) -> str:
        completion = cmd.get("completion", cmd["name"])
        if "action" not in cmd:
            # Skill completions already include the space before arguments.
            completion += self.text.partition(" ")[2]
        return completion

    def _menu_confirm(self) -> None:
        text = self.text.strip()
        token = text.split(" ", 1)[0]
        known = {cmd["name"] for cmd in self._candidates}
        if token in known and (text != token or not self._menu_navigated):
            # Explicit navigation on a bare prefix may pick a longer command
            # (e.g. /task → /task-list). Never discard a typed argument.
            self.close_menu()
            self._actions.execute_command(text)
            return
        matches = self._matches
        if matches and 0 <= self._menu_index < len(matches):
            cmd = matches[self._menu_index]
            self.close_menu()
            self._actions.execute_command(self._menu_completion(cmd).rstrip())
            return
        self.close_menu()
        self._actions.execute_command(token)

    def handle_input_up(self) -> None:
        if self.menu_open:
            self._menu_move(-1)
            return
        if not self._at_first_display_row():
            self.action_cursor_up()  # move inside the draft first
            return
        text = self._actions.recall_queued()
        if text is not None:
            self.set_draft(text)
            return
        if self._hist_pos is None:
            self._hist_pos = len(self.draft_history)
            self._hist_draft = self.draft
        if self._hist_pos > 0:
            self._hist_pos -= 1
            self.set_draft(self.draft_history[self._hist_pos])

    def handle_input_down(self) -> None:
        if self.menu_open:
            self._menu_move(1)
            return
        if not self._at_last_display_row():
            self.action_cursor_down()
            return
        if self._hist_pos is None:
            return
        self._hist_pos += 1
        if self._hist_pos >= len(self.draft_history):
            self._hist_pos = None
            self.set_draft(self._hist_draft)
        else:
            self.set_draft(self.draft_history[self._hist_pos])

    def handle_input_tab(self) -> bool:
        """Tab completes the highlighted candidate; without the menu it
        returns ``False`` so the TextArea inserts its indent."""
        if self.menu_open and self._matches:
            cmd = self._matches[self._menu_index]
            self.set_draft(self._menu_completion(cmd))
            self.sync_menu()
            return True
        return False
