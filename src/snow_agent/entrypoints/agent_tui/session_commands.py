"""Session commands: ``/sessions``, ``/resume``, ``/fork``, ``/new``, ``/clear``, ``/compact``.

The chat binding owns connection changes. This module parses commands, opens
pickers and triggers viewport resets and replay.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from ...core.agent_buddy_store import BuddyPreview
from ...core.agent_runtime import SessionInfo
from ...core.agent_session_store import ReplayTurn
from ...core.agent_unfinished import UnfinishedTurn
from ...core.errors import SnowError
from .background_ui import post_orphaned_bg_note
from .fork_picker import ForkPickerScreen
from .history_replay import build_history_blocks
from .session_picker import (
    BuddyForkScreen,
    SessionPickerScreen,
)
from .transcript import TranscriptWriter, UnfinishedReplay


@dataclass(frozen=True)
class _ForkContext:
    """Metadata carried across a ``/fork`` session switch for replay presentation."""

    source_id: str
    turn_no: int
    total_turns: int

    def divider(self, new_id: str, model_id: str) -> str:
        return (
            f"forked {new_id} from {self.source_id}"
            f" · turns 1–{self.turn_no} of {self.total_turns} · {model_id}"
        )

    def note(self) -> str:
        return (
            f"Forked at turn #{self.turn_no}. Original session {self.source_id} kept on disk "
            f"(/resume {self.source_id} to return). Workspace files on disk were not modified."
        )


class SessionCommands:
    """Listing, resuming and starting over, plus the switch guard they share."""

    def __init__(self, app: Any) -> None:
        self._app = app

    def compact(self, argument: str) -> None:
        app = self._app
        app._input.set_draft("")
        if argument:
            app._writer.post_line("Usage: /compact", "error")
            return
        try:
            app._chat.start_compaction()
        except SnowError as err:
            app._writer.post_line(err.message, "note")

    def resume(self, argument: str) -> None:
        """/resume [ID|all] and /sessions [ID|all]: browse or switch to live and saved sessions."""
        arg = argument.strip()
        show_all = arg.lower() == "all"
        if arg and not show_all:
            if self.switch_blocked("switch sessions"):
                return
            self._app._input.set_draft("")
            self._resume_session(arg)
            return
        try:
            sessions = self.collect_sessions(
                cwd=None if show_all else str(self._app._workspace),
                include_buddies=not show_all,
            )
        except SnowError as err:
            self._app._writer.post_line(self.command_error_text(err, "/resume"), "error")
            return
        if self.switch_blocked("switch sessions"):
            return
        self._app._input.set_draft("")
        if not sessions:
            self._app._writer.post_line(
                "No saved agent sessions in this workspace yet.", "note"
            )
            return
        self._app.push_screen(
            SessionPickerScreen(sessions, self.current_session_id(), self._app.cancel_exit_window),
            self._session_picked,
        )

    def collect_sessions(
        self, *, cwd: str | None = None, include_buddies: bool = True
    ) -> list[dict[str, Any]]:
        """Collect live and saved session metadata, placing live sessions first."""
        from ...core.agent_sessions import agent_sessions_list

        companions: dict[str, list[dict]] = {}
        if include_buddies:
            for buddy in self._app._chat.runtime.list_buddy_sessions():
                companions.setdefault(buddy["parent_id"], []).append(buddy)
        live_rows: list[dict[str, Any]] = []
        saved_rows: list[dict[str, Any]] = []
        cursor = None
        while True:
            result = agent_sessions_list(cwd=cwd, limit=100, cursor=cursor)
            for session in result["sessions"]:
                busy = session.get("live") in ("running", "waiting", "background", "paused")
                bucket = live_rows if busy else saved_rows
                bucket.append(session)
                bucket.extend(companions.get(session["session_id"], ()))
            cursor = result["pagination"]["next_cursor"]
            if cursor is None:
                return [*live_rows, *saved_rows]

    def _session_picked(self, session_id: str | None) -> None:
        self._app._input.focus()
        if not session_id:
            return
        if not self.switch_blocked("switch sessions"):
            self._resume_session(session_id)

    def _resume_session(self, session_id: str) -> None:
        try:
            if session_id.startswith("b-"):
                self._preview_buddy(self._app._chat.runtime.preview_buddy(session_id))
                return
            self._app._chat.request_switch_to_resumed(
                session_id,
                config=self.models_config(),
                on_done=self._on_resumed_switched,
            )
        except SnowError as err:
            if err.code == "session_unavailable":
                self._app._writer.post_line("saved sessions are not available here.", "note")
                return
            self._app._writer.post_line(self.command_error_text(err, "/resume"), "error")

    def _preview_buddy(self, preview: BuddyPreview) -> None:
        """Print the read-only snapshot outside the active chat's redraw history."""
        app = self._app
        app._turn_tail.flush()
        writer = TranscriptWriter(
            app.write_transcript_or_sink, width=app._writer.width, palette=app._writer._palette,
        )
        divider = f"Buddy · {preview.name} · {preview.buddy_id} · from {preview.parent_id}"
        writer.replay_session(
            preview.buddy_id, preview.turns, total_turns=len(preview.turns),
            model_id=preview.model_id, divider=divider,
        )
        app._input.disabled = True
        app.push_screen(
            BuddyForkScreen(preview.name, app.cancel_exit_window),
            lambda confirmed: self._decide_fork(preview, confirmed),
        )

    def _decide_fork(self, preview: BuddyPreview, confirmed: bool) -> None:
        app = self._app
        app._input.disabled = False
        app._input.focus()
        if confirmed:
            try:
                target = app._chat.runtime.fork_buddy(preview)
                app._chat.request_switch_to_resumed(
                    target, config=self.models_config(),
                    on_done=lambda info: self._on_resumed_switched(info, previewed=True),
                )
                return
            except SnowError as err:
                app._writer.post_line(self.command_error_text(err, "/resume"), "error")
        app._writer.divider(f"Back to chat · {self.current_session_id()}")

    def fork(self, argument: str) -> None:
        """/fork [TURN]: branch the current session up to a chosen turn into a new chat."""
        if self._fork_blocked():
            return
        arg = argument.strip()
        self._app._input.set_draft("")
        target_turn: int | None = None
        if arg:
            raw = arg[1:] if arg.startswith("#") and len(arg) > 1 else arg
            try:
                target_turn = int(raw)
            except ValueError:
                self._app._writer.post_line("Usage: /fork [TURN]", "error")
                return
        try:
            turns = self._app._chat.list_fork_turns()
        except SnowError as err:
            if err.code == "session_unavailable":
                self._app._writer.post_line("Saved sessions are not available here.", "note")
                return
            self._app._writer.post_line(self.command_error_text(err, "/fork"), "error")
            return
        if not turns:
            self._app._writer.post_line("No completed turns to fork yet.", "note")
            return
        total_turns = len(turns)
        if target_turn is not None:
            if not (1 <= target_turn <= total_turns):
                self._app._writer.post_line(
                    f"Turn {target_turn} out of range (1–{total_turns}).", "error"
                )
                return
            self._fork_to_turn(target_turn, total_turns=total_turns)
            return
        self._app.push_screen(
            ForkPickerScreen(
                turns,
                self.current_session_id(),
                self._app.cancel_exit_window,
                running_bg_count=self._app._chat.background_running_count,
            ),
            lambda picked: self._fork_picked(picked, total_turns=total_turns),
        )

    def _fork_blocked(self) -> bool:
        if self.switch_blocked("fork sessions"):
            return True
        chat = self._app._chat
        if chat.hosted and (chat.turn_running or chat.pending_items):
            self._app._writer.post_line(
                "Stop the turn (ctrl+c) and recall pending messages (↑)"
                " before you fork sessions.",
                "note",
            )
            return True
        return False

    def _fork_picked(self, turn_no: int | None, *, total_turns: int) -> None:
        self._app._input.focus()
        if turn_no is None:
            return
        if not self._fork_blocked():
            self._fork_to_turn(turn_no, total_turns=total_turns)

    def _fork_to_turn(self, turn_no: int, *, total_turns: int) -> None:
        source_id = self.current_session_id() or ""
        try:
            new_session_id = self._app._chat.fork_session(turn_no)
            fork_context = _ForkContext(
                source_id=source_id,
                turn_no=turn_no,
                total_turns=total_turns,
            )
            self._app._chat.request_switch_to_resumed(
                new_session_id,
                config=self.models_config(),
                on_done=lambda info: self._on_resumed_switched(
                    info, fork_context=fork_context
                ),
            )
        except SnowError as err:
            if err.code == "session_unavailable":
                self._app._writer.post_line("Saved sessions are not available here.", "note")
                return
            if err.code in ("session_switch_blocked", "session_empty"):
                self._app._writer.post_line(err.message, "note")
                return
            self._app._writer.post_line(self.command_error_text(err, "/fork"), "error")

    def _on_resumed_switched(
        self,
        info: SessionInfo,
        *,
        previewed: bool = False,
        fork_context: _ForkContext | None = None,
    ) -> None:
        app = self._app
        app._turn_tail.clear_history()
        app._writer.tool_detail = False
        app._input.reset_recall()
        app._session_changed()
        if previewed:
            # The copy matches the printed preview. Only populate the detail
            # redraw history, without printing the entire conversation twice.
            app._writer.reset_screen()
            app._turn_tail.append_history(build_history_blocks(
                info.turns, width=app._writer.width, palette=app._writer._palette,
            ))
            app._writer.divider(f"Independent chat · {info.session_id} · {info.entry.id}")
            self._resume_notes(info)
            return
        app._screen_reset.start(
            after=lambda: self._replay_session(info, fork_context=fork_context)
        )

    def _replay_session(
        self, info: SessionInfo, *, fork_context: _ForkContext | None = None
    ) -> None:
        self._app._writer.reset_screen()
        session_id = info.session_id or ""
        divider = (
            fork_context.divider(session_id, info.entry.id)
            if fork_context is not None
            else None
        )
        self.replay(
            session_id,
            info.turns,
            total_turns=info.total_turns,
            model_id=info.entry.id,
            divider=divider,
            unfinished=info.unfinished,
        )
        self._resume_notes(info)
        if fork_context is not None:
            self._app._writer.post_line(fork_context.note(), "note")

    def _resume_notes(self, info: SessionInfo) -> None:
        self._app._chat.attach_loop()
        for note in info.notes:
            self._app._writer.post_line(note, "note")
        post_orphaned_bg_note(self._app._chat, self._app._writer)
        self._app._chat.retry_model_request(automatic=True)

    def replay(
        self,
        session_id: str,
        turns: Iterable[ReplayTurn],
        *,
        total_turns: int,
        model_id: str,
        divider: str | None = None,
        unfinished: UnfinishedTurn | None = None,
    ) -> None:
        """Append the saved transcript as committed terminal rows."""
        app = self._app
        writer = app._writer
        turn_list = tuple(turns)
        if unfinished is not None:
            turn_list += (UnfinishedReplay.from_record(unfinished),)
        header = divider or f"resumed {session_id} · {total_turns} turns · {model_id}"
        has_prior = bool(app._turn_tail.history_blocks)
        app._turn_tail.flush()
        holding = writer.visual_thinking
        writer.visual_thinking = False
        try:
            with app._turn_tail.pause_history_recording():
                writer.replay_session(
                    session_id,
                    turn_list,
                    total_turns=total_turns,
                    model_id=model_id,
                    divider=header,
                )
        finally:
            writer.visual_thinking = holding
        app._turn_tail.append_history(
            build_history_blocks(
                turn_list,
                divider=header,
                has_prior_output=has_prior,
                width=writer.width,
                palette=writer._palette,
            )
        )

    def models_config(self) -> Any:
        from ...core.agent_models import ModelsConfig

        return ModelsConfig(
            entries=self._app._entries,
            default_id=self._app._default_model_id,
            config_path=self._app._config_path,
        )

    def current_session_id(self) -> str | None:
        return self._app._chat.session_id

    def command_error_text(self, err: SnowError, command: str) -> str:
        steps = " ".join(err.next_steps or ())
        text = f"{command}: error[{err.code}]: {err.message}"
        return f"{text}\n  next: {steps}" if steps else text

    def switch_blocked(self, action: str) -> bool:
        try:
            self._app._chat.check_switch_allowed(action)
        except SnowError as err:
            self._app._writer.post_line(err.message, "note")
            return True
        return False

    def start_fresh(self) -> None:
        """/new and /clear: the conversation leaves the screen like a new chat."""
        previous = (
            f"previous session {self._app._chat.session_id} kept on disk."
            if self._app._chat.persisted and self._app._chat.session_id
            else None
        )

        def _after_new(_info: SessionInfo) -> None:
            self._app._turn_tail.clear_history()
            self._app._input.reset_recall()
            self._app._screen_reset.start(previous)
            self._app._update_status_model()

        try:
            self._app._chat.request_switch_to_new(kind="new", on_done=_after_new)
        except SnowError as err:
            self._app._writer.post_line(err.message, "note")
