"""Declarations of the ``agent sessions`` commands: list, show and delete the
built-in agent's saved conversation sessions."""

from __future__ import annotations

from .types import ArgDecl, CommandDecl, _flag, _leaf, _value

AGENT_SESSIONS_LIST = _leaf(
    path=("agent", "sessions", "list"),
    summary="List saved built-in agent sessions, newest activity first.",
    usage="snow-agent agent sessions list [--cwd PATH] [--limit N] [--cursor TOKEN]",
    details=(
        "Lists the built-in agent's saved conversation sessions (from"
        " 'agent chat' and 'agent run') with their workspace, model, title,"
        " summary, turn count and timestamps. These sessions are the built-in"
        " agent's own persisted conversation history in agent_sessions.sqlite3"
        " under the configuration directory - delegated-task storage is a"
        " separate database. Pass --cwd to only list sessions bound to one"
        " workspace (the directory need not exist anymore). The listing is"
        " ordered by last activity and pages with --cursor; a session marked"
        " [active] is currently open in another running process and cannot be"
        " resumed or deleted until that process closes."
    ),
    options=(
        _value(
            "--cwd",
            "PATH",
            "Only list sessions bound to this workspace directory (resolved"
            " before comparison).",
        ),
        _value(
            "--limit",
            "N",
            "Page size between 1 and 100 (default 20).",
        ),
        _value(
            "--cursor",
            "TOKEN",
            "Opaque pagination token from a previous page's next_cursor.",
        ),
    ),
    examples=(
        "snow-agent agent sessions list",
        "snow-agent agent sessions list --json",
        "snow-agent agent sessions list --cwd /workspace/repo --json",
    ),
    output=(
        "stdout: one block per session (id, local time, turns, model, active"
        " marker, title, cwd, summary) plus a 'next:' line when another page"
        " exists; --json: {schema_version, ok, sessions:[{session_id, cwd,"
        " model_id, thinking, title, summary, turn_count, message_count,"
        " created_at, updated_at, active}], pagination:{limit, has_more,"
        " next_cursor}}."
    ),
    errors=(
        ("invalid_option_value", "The --limit or --cursor value is invalid."),
    ),
    side_effects="None; offline and read-only (a missing store lists as empty).",
    next_steps=(
        "snow-agent agent chat --continue",
        "snow-agent agent sessions show SESSION_ID",
    ),
)


AGENT_SESSIONS_SHOW = _leaf(
    path=("agent", "sessions", "show"),
    summary="Show one saved built-in agent session's turns (and messages).",
    usage=(
        "snow-agent agent sessions show SESSION_ID [--messages] [--limit N]"
        " [--json]"
    ),
    details=(
        "Prints one saved built-in agent session's metadata and its finished"
        " turns: the user text preview, reply preview, tool call count,"
        " changed files and timestamps per turn. --messages additionally"
        " returns the full protocol-neutral message list (every text,"
        " thinking, tool call and tool result part) for programmatic"
        " consumption. In JSON, assistant messages can include request_metrics"
        " with the step number within the turn, first event and model latency,"
        " tool batch timing and counts, estimated input and reported token"
        " counts (null when unknown). Optional progress on assistant steps and"
        " background notifications reports evidence, off-goal reads, repeats,"
        " changes, checks, goal relation and delivery readiness by msg_index."
        " acceptance tracks unknown, insufficient, ready or satisfied, and"
        " can_finish gates final-answer acceptance when evidence is insufficient."
        " --limit bounds the most recent turns or"
        " messages returned. This inspects the built-in agent's own"
        " conversation history - delegated-task details live in"
        " 'task show'."
    ),
    arguments=(
        ArgDecl(name="SESSION_ID", help="A session id from 'agent sessions list' (s-<16 hex>)."),
    ),
    options=(
        _flag(
            "--messages",
            "Include the full deserialized message list in the output.",
        ),
        _value(
            "--limit",
            "N",
            "Cap the returned turns (or messages with --messages) at the most"
            " recent N, between 1 and 500.",
        ),
    ),
    examples=(
        "snow-agent agent sessions show s-9a1b2c3d4e5f6071",
        "snow-agent agent sessions show s-9a1b2c3d4e5f6071 --messages --json",
    ),
    output=(
        "stdout: session metadata and one block per turn (text mode); --json:"
        " {schema_version, ok, session:{session_id, cwd, model_id, thinking,"
        " title, summary, turn_count, message_count, created_at, updated_at,"
        " active}, turns:[{turn_no, model_id, thinking, user_preview,"
        " reply_preview, tool_call_count, files, created_at}]}, plus"
        " messages:[{msg_index, turn_no, role, parts, created_at}] with"
        " --messages. Optional messages[].request_metrics on assistant steps:"
        " {request_no, first_event_ms, model_ms, tool_batch_ms, tool_call_count,"
        " tool_error_count, estimated_input_tokens, context_window, input_tokens,"
        " output_tokens, reasoning_tokens, cached_input_tokens,"
        " cache_creation_input_tokens}. Optional messages[].progress:"
        " {scope, batch, advanced, last_advance, last_change, answer, delivery_for,"
        " deliveries, new_evidence, off_goal_evidence, repeated, repeat_sources,"
        " empty_searches, failures, repeated_failures, changes, unchanged,"
        " checks_passed, checks_failed, pending_tools, closed_tools, checks_due,"
        " current_passes, stall_reason, acceptance, goal_relation, goal_insights,"
        " remaining, can_finish}."
    ),
    errors=(
        ("session_not_found", "No session with this id exists."),
        ("session_corrupt", "The stored record or a message payload is damaged."),
        (
            "session_store_version_too_new",
            "The session store was written by a newer snow-agent build.",
        ),
        ("invalid_option_value", "The --limit value is out of range."),
    ),
    side_effects="None; offline and read-only.",
    next_steps=(
        "snow-agent agent chat --session SESSION_ID",
        "snow-agent agent sessions delete SESSION_ID",
    ),
)


AGENT_SESSIONS_DELETE = _leaf(
    path=("agent", "sessions", "delete"),
    summary="Delete one saved built-in agent session.",
    usage="snow-agent agent sessions delete SESSION_ID",
    details=(
        "Permanently removes one saved built-in agent session: its metadata,"
        " turn records and persisted messages. The deletion refuses when the"
        " session is currently open in another running process"
        " (session_in_use); deleting never touches delegated tasks or any"
        " workspace file."
    ),
    arguments=(
        ArgDecl(name="SESSION_ID", help="The session id to delete (s-<16 hex>)."),
    ),
    examples=("snow-agent agent sessions delete s-9a1b2c3d4e5f6071 --json",),
    output=(
        "stdout: a deletion confirmation; --json: {schema_version, ok,"
        " deleted, session_id}."
    ),
    errors=(
        ("session_not_found", "No session with this id exists."),
        ("session_in_use", "Another running process holds that session."),
        (
            "session_store_version_too_new",
            "The session store was written by a newer snow-agent build.",
        ),
    ),
    side_effects=(
        "Deletes the session's rows from agent_sessions.sqlite3 in the"
        " configuration directory and removes its lock file."
    ),
    next_steps=("snow-agent agent sessions list",),
)


AGENT_SESSIONS = CommandDecl(
    path=("agent", "sessions"),
    summary="Manage the built-in agent's saved conversation sessions.",
    usage="snow-agent agent sessions SUBCOMMAND [OPTIONS]",
    details=(
        "The built-in agent persists every finished turn of 'agent chat' and"
        " 'agent run' into agent_sessions.sqlite3 under the configuration"
        " directory (mode 0600, entirely separate from delegated-task"
        " storage). List the saved sessions with their workspace, model and"
        " title, inspect one session's turns or full protocol-neutral"
        " messages, resume one with 'agent chat --session ID' or"
        " 'agent run --session ID', or delete one. A session can be open in"
        " only one process at a time; listings mark such sessions [active]."
        " These sessions are never delegated tasks; 'task' commands operate"
        " on a different store."
    ),
    examples=("snow-agent agent sessions list",),
    next_steps=("snow-agent agent sessions show SESSION_ID",),
    subcommands=(AGENT_SESSIONS_LIST, AGENT_SESSIONS_SHOW, AGENT_SESSIONS_DELETE),
)
