"""The saved-session commands: ``/sessions``, ``/resume``, ``/new`` and ``/clear``.

Listing and switching use the persistence controller the app was opened
with; a fresh session keeps a saved one on disk and only resets the screen.
The chat app routes these commands here and owns nothing about them.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from ...core.agent_session_store import ReplayTurn
from ...core.agent_sessions import OpenedSession
from ...core.errors import SnowError
from .background_ui import post_orphaned_bg_note
from .history_replay import build_history_blocks
from .session_picker import (
    SESSIONS_LISTING_LIMIT,
    SessionPickerScreen,
    format_sessions_listing,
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
        elif app._chat.goal_running:
            app._writer.post_line("Pause the running goal before using /compact.", "note")
        elif app.turn_running:
            app._writer.post_line("Wait for the active turn to finish before /compact.", "note")
        elif app._chat.pending_request is not None:
            app._writer.post_line("Pending model request. Use /retry or /retry cancel.", "note")
        else:
            app._chat.start_compaction()

    def list_saved(self, argument: str) -> None:
        """/sessions [all]: the workspace's (or every workspace's) recent sessions."""
        self._app._input.set_draft("")
        from ...core.agent_sessions import agent_sessions_list

        show_all = argument.strip().lower() == "all"
        try:
            result = agent_sessions_list(
                cwd=None if show_all else str(self._app._workspace),
                limit=SESSIONS_LISTING_LIMIT,
            )
        except SnowError as err:
            self._app._writer.post_line(self.command_error_text(err, "/sessions"), "error")
            return
        sessions = result["sessions"]
        self._app._writer.post_result(
            f"Saved sessions · {len(sessions)}",
            format_sessions_listing(
                sessions, self.current_session_id(), show_cwd=show_all,
                width=max(1, self._app._writer.width - 2),
            ),
        )

    def resume(self, argument: str) -> None:
        """/resume [ID]: switch to a saved session or browse the workspace history."""
        if self.switch_blocked("switch sessions"):
            return
        self._app._input.set_draft("")
        if argument.strip():
            self._resume_session(argument.strip())
            return
        try:
            sessions = self._workspace_sessions()
        except SnowError as err:
            self._app._writer.post_line(self.command_error_text(err, "/resume"), "error")
            return
        if not sessions:
            self._app._writer.post_line(
                "No saved agent sessions in this workspace yet.", "note"
            )
            return
        self._app.push_screen(
            SessionPickerScreen(sessions, self.current_session_id(), self._app.cancel_exit_window),
            self._session_picked,
        )

    def _workspace_sessions(self) -> list[dict[str, Any]]:
        """Collect listing metadata so the picker can filter across every page."""
        from ...core.agent_sessions import agent_sessions_list

        cwd = str(self._app._workspace)
        sessions = []
        cursor = None
        while True:
            result = agent_sessions_list(cwd=cwd, limit=100, cursor=cursor)
            sessions.extend(result["sessions"])
            cursor = result["pagination"]["next_cursor"]
            if cursor is None:
                return sessions

    def _session_picked(self, session_id: str | None) -> None:
        self._app._input.focus()
        if session_id and not self.switch_blocked("switch sessions"):
            self._resume_session(session_id)

    def _resume_session(self, session_id: str) -> None:
        persistence = self._app._persistence
        if persistence is None:
            self._app._writer.post_line("saved sessions are not available here.", "note")
            return
        try:
            opened = persistence.resume_in_place(
                session_id,
                config=self.models_config(),
                current_workspace=self._app._workspace,
            )
        except SnowError as err:
            self._app._writer.post_line(self.command_error_text(err, "/resume"), "error")
            return
        if not self._app._chat.after_subagent_shutdown(lambda: self._switch_to_resumed(opened)):
            self._switch_to_resumed(opened)

    def _switch_to_resumed(self, opened: OpenedSession) -> None:
        app = self._app
        app._turn_tail.clear_history()
        app._writer.tool_detail = False
        app._chat.load_resumed_session(opened.entry, opened.thinking, opened.messages)
        app._input.reset_recall()
        app._session_changed()
        app._screen_reset.start(after=lambda: self._replay_session(opened))

    def _replay_session(self, opened: OpenedSession) -> None:
        self._app._writer.reset_screen()
        self.replay(
            opened.session_id,
            opened.turns,
            total_turns=opened.total_turns,
            model_id=opened.entry.id,
        )
        for note in opened.notes:
            self._app._writer.post_line(note, "note")
        post_orphaned_bg_note(self._app.session, self._app._writer)
        self._app._chat.retry_model_request(automatic=True)

    def replay(
        self, session_id: str, turns: Iterable[ReplayTurn], *, total_turns: int, model_id: str
    ) -> None:
        """Append the saved transcript as committed terminal rows."""
        app = self._app
        writer = app._writer
        turn_list = tuple(turns)
        has_prior = bool(app._turn_tail.history_blocks)
        holding = writer.visual_thinking
        writer.visual_thinking = False
        try:
            with app._turn_tail.pause_history_recording():
                writer.replay_session(
                    session_id, turn_list, total_turns=total_turns, model_id=model_id
                )
        finally:
            writer.visual_thinking = holding
        app._turn_tail.append_history(
            build_history_blocks(
                turn_list,
                divider=f"resumed {session_id} · {total_turns} turns · {model_id}",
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
        persistence = self._app._persistence
        return persistence.session_id if persistence is not None else None

    def command_error_text(self, err: SnowError, command: str) -> str:
        steps = " ".join(err.next_steps or ())
        text = f"{command}: error[{err.code}]: {err.message}"
        return f"{text}\n  next: {steps}" if steps else text

    def switch_blocked(self, action: str) -> bool:
        if self._app.turn_running or self._app._chat.has_pending_inbox:
            self._app._writer.post_line(
                f"Stop the turn (ctrl+c) and recall pending messages (↑)"
                f" before you {action}.",
                "note",
            )
            return True
        return False

    def start_fresh(self) -> None:
        """/new and /clear: the conversation leaves the screen like a new chat."""
        if self._app._chat.after_subagent_shutdown(self.start_fresh):
            return
        previous = None
        persistence = self._app._persistence
        if persistence is not None and persistence.persisted:
            previous = f"previous session {persistence.session_id} kept on disk."
        self._app._turn_tail.clear_history()
        self._app._chat.start_new_session()
        self._app._input.reset_recall()
        self._app._screen_reset.start(previous)
        self._app._update_status_model()
