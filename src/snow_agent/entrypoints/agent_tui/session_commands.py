"""The saved-session commands: ``/sessions``, ``/resume``, ``/new``, ``/clear``, ``/compact``.

All session switching, lock validation and compaction execute through
:class:`AgentRuntime` (via ``app._chat``); this module only parses slash
command arguments, opens pickers and triggers viewport resets / replay.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from ...core.agent_buddy_store import BuddyPreview
from ...core.agent_runtime import SessionInfo
from ...core.agent_session_store import ReplayTurn
from ...core.errors import SnowError
from .background_ui import post_orphaned_bg_note
from .history_replay import build_history_blocks
from .session_picker import (
    SESSIONS_LISTING_LIMIT,
    BuddyForkScreen,
    SessionPickerScreen,
    format_sessions_listing,
)
from .transcript import TranscriptWriter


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
                width=max(1, self._app._writer.row_width - 2),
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
        companions: dict[str, list[dict]] = {}
        for buddy in self._app._chat.runtime.list_buddy_sessions():
            companions.setdefault(buddy["parent_id"], []).append(buddy)
        sessions = []
        cursor = None
        while True:
            result = agent_sessions_list(cwd=cwd, limit=100, cursor=cursor)
            for session in result["sessions"]:
                sessions.append(session)
                sessions.extend(companions.get(session["session_id"], ()))
            cursor = result["pagination"]["next_cursor"]
            if cursor is None:
                return sessions

    def _session_picked(self, session_id: str | None) -> None:
        self._app._input.focus()
        if session_id and not self.switch_blocked("switch sessions"):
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

    def _on_resumed_switched(self, info: SessionInfo, *, previewed: bool = False) -> None:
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
        app._screen_reset.start(after=lambda: self._replay_session(info))

    def _replay_session(self, info: SessionInfo) -> None:
        self._app._writer.reset_screen()
        self.replay(
            info.session_id or "",
            info.turns,
            total_turns=info.total_turns,
            model_id=info.entry.id,
        )
        self._resume_notes(info)

    def _resume_notes(self, info: SessionInfo) -> None:
        for note in info.notes:
            self._app._writer.post_line(note, "note")
        post_orphaned_bg_note(self._app._chat, self._app._writer)
        self._app._chat.retry_model_request(automatic=True)

    def replay(
        self, session_id: str, turns: Iterable[ReplayTurn], *, total_turns: int, model_id: str
    ) -> None:
        """Append the saved transcript as committed terminal rows."""
        app = self._app
        writer = app._writer
        turn_list = tuple(turns)
        has_prior = bool(app._turn_tail.history_blocks)
        app._turn_tail.flush()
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
