"""Discoverable operations for live and saved built-in chats."""

from __future__ import annotations

from .types import ArgDecl, CommandDecl, _flag, _leaf, _value

AGENT_SESSIONS_LIST = _leaf(
    path=("agent", "sessions", "list"),
    summary="List live and saved built-in agent sessions, newest activity first.",
    usage="snow-agent agent sessions list [--cwd PATH] [--limit N] [--cursor TOKEN]",
    details=(
        "Lists the built-in agent's saved conversation sessions (from"
        " 'agent chat' and 'agent run') with their workspace, model, title,"
        " summary, turn count and timestamps. These sessions are the built-in"
        " agent's own JSONL histories indexed by agent_sessions.sqlite3"
        " under the configuration directory - delegated-task storage is a"
        " separate database. Pass --cwd to only list sessions bound to one"
        " workspace (the directory need not exist anymore). The listing is"
        " ordered by last activity and pages with --cursor; a session marked"
        " [active] is open in another process. A live state means you can"
        " attach with agent chat --session ID, even before the first turn completes."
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
        " created_at, updated_at, active, live?, tool?, queued?}], pagination:{limit, has_more,"
        " next_cursor}}."
    ),
    errors=(
        ("invalid_option_value", "The --limit or --cursor value is invalid."),
    ),
    side_effects="Offline. Missing stores list as empty. Older stores are backed up and migrated.",
    next_steps=(
        "snow-agent agent chat --continue",
        "snow-agent agent sessions show SESSION_ID",
    ),
)


AGENT_SESSIONS_SHOW = _leaf(
    path=("agent", "sessions", "show"),
    summary="Show one live or saved built-in agent session's turns (and messages).",
    usage=(
        "snow-agent agent sessions show SESSION_ID [--messages] [--limit N]"
        " [--json]"
    ),
    details=(
        "Live sessions include state, current tool, queue size and a reply preview."
        " Prints one saved built-in agent session's metadata and its finished"
        " turns: the user text preview, reply preview, tool call count,"
        " changed files and timestamps per turn. An unfinished turn has a separate"
        " preview and is excluded from counts and --messages. --messages additionally"
        " returns the full protocol-neutral message list (every text,"
        " thinking, tool call and tool result part) for programmatic"
        " consumption. In JSON, assistant messages can include request_metrics"
        " with the step number within the turn, first event and model latency,"
        " tool batch timing and counts, estimated input and reported token"
        " counts (null when unknown). Optional progress on assistant steps and"
        " background notifications reports evidence, repeats, changes, checks and"
        " outstanding work by msg_index. can_finish is advisory, acceptance is"
        " unknown. --limit bounds the most recent turns or"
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
        " reply_preview, tool_call_count, files, files_incomplete?, created_at}]}, plus"
        " messages:[{msg_index, turn_no, role, parts, created_at}] with"
        " --messages. Optional unfinished: {state, user_preview, reply_preview,"
        " tool_call_count, files, files_incomplete?, created_at, updated_at, error_code?}."
        " Optional messages[].request_metrics on assistant steps:"
        " {request_no, first_event_ms, model_ms, tool_batch_ms, tool_call_count,"
        " tool_error_count, estimated_input_tokens, context_window, input_tokens,"
        " output_tokens, reasoning_tokens, cached_input_tokens,"
        " cache_creation_input_tokens}. Optional messages[].progress:"
        " {scope, batch, advanced, last_advance, last_change, answer, delivery_for,"
        " deliveries, new_evidence, repeated, repeat_sources, empty_searches,"
        " failures, repeated_failures, changes, unchanged, checks_passed,"
        " checks_failed, pending_tools, closed_tools, checks_due, current_passes,"
        " remaining, can_finish, acceptance}."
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
    side_effects="Offline. Older stores are backed up and migrated on first access.",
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
        " configuration directory and removes sessions/<id>.jsonl and its lock file."
    ),
    next_steps=("snow-agent agent sessions list",),
)


_SID = ArgDecl(name="SESSION_ID", help="A live session from agent sessions list.")
_PROMPT = ArgDecl(name="PROMPT", required=False, help="Message text or pipe UTF-8 on stdin.")
_LIVE_ERRORS = (
    ("session_not_live", "The host has exited. Open saved history with agent chat --session ID."),
    ("session_disconnected", "The local connection closed."),
)

AGENT_SESSIONS_CREATE = _leaf(
    path=("agent", "sessions", "create"),
    summary="Start a new local chat in the background and return its ID immediately.",
    usage="snow agent sessions create [PROMPT] [--cwd PATH] [--config PATH] [--model ID]",
    details="Runs independently of the terminal. Attach with agent chat --session ID. "
            "The host exits when work finishes and no terminal is attached.",
    arguments=(_PROMPT,),
    options=(_value("--cwd", "PATH", "Workspace directory."),
             _value("--config", "PATH", "Model configuration."),
             _value("--model", "ID", "Model selection.")),
    examples=("snow agent sessions create 'Review the project' --json",),
    output="Session ID and attach command. JSON includes session_id, cwd and model_id.",
    errors=(("invalid_task_input", "Provide a prompt."),
            ("session_start_failed", "The local host could not start.")),
    side_effects="Starts an independent Auto session with workspace file and shell access.",
    next_steps=("snow agent chat --session SESSION_ID",),
)

AGENT_SESSIONS_SEND = _leaf(
    path=("agent", "sessions", "send"),
    summary="Send a message to a live chat.",
    usage="snow agent sessions send SESSION_ID [PROMPT] [--steer]",
    details="Queue a new turn or use --steer to correct a running turn.",
    arguments=(_SID, _PROMPT),
    options=(_flag("--steer", "Steer the current turn at a safe boundary."),),
    examples=("snow agent sessions send s-9a1b2c3d4e5f6071 'Focus on tests' --steer",),
    output="Acknowledgement. JSON includes session_id and accepted.",
    errors=_LIVE_ERRORS + (("invalid_task_input", "Provide a prompt."),),
    side_effects="Submits input to a live session with workspace file and shell access.",
    next_steps=("snow agent sessions show SESSION_ID",),
)

AGENT_SESSIONS_WATCH = _leaf(
    path=("agent", "sessions", "watch"),
    summary="Follow a live chat through the end of the current turn.",
    usage="snow agent sessions watch SESSION_ID",
    details="Stream answer text and tool names. Disconnecting leaves the turn running.",
    arguments=(_SID,),
    examples=("snow agent sessions watch s-9a1b2c3d4e5f6071",),
    output="Text stream or one JSON result with session_id, outcome and optional reply.",
    errors=_LIVE_ERRORS,
    side_effects="Local observation only.",
    next_steps=("snow agent sessions show SESSION_ID",),
)

AGENT_SESSIONS_STOP = _leaf(
    path=("agent", "sessions", "stop"),
    summary="Interrupt the running turn in a live chat.",
    usage="snow agent sessions stop SESSION_ID",
    details="Cancels current execution. Saved turns remain available.",
    arguments=(_SID,),
    examples=("snow agent sessions stop s-9a1b2c3d4e5f6071",),
    output="Acknowledgement. JSON includes session_id and accepted.",
    errors=_LIVE_ERRORS,
    side_effects="Interrupts the current turn and its running tool.",
    next_steps=("snow agent sessions list",),
)


AGENT_SESSIONS = CommandDecl(
    path=("agent", "sessions"),
    summary="Create, inspect and control live and saved conversations.",
    usage="snow-agent agent sessions SUBCOMMAND [OPTIONS]",
    details=(
        "The built-in agent persists every finished turn of 'agent chat' and"
        " 'agent run' in sessions/<id>.jsonl, one message per line,"
        " indexed by agent_sessions.sqlite3 under the configuration"
        " directory (POSIX mode 0600, entirely separate from delegated-task"
        " storage). List the saved sessions with their workspace, model and"
        " title, inspect one session's turns or full protocol-neutral"
        " messages, resume one with 'agent chat --session ID' or"
        " 'agent run --session ID', or delete one. A session has"
        " one owning process at a time. Both agent chat and sessions create start"
        " independent interactive hosts. Attach multiple"
        " terminals with agent chat --session ID. Leave a running chat with ctrl+d"
        " or /exit (press y to keep it running in the background)."
        " These sessions are never delegated tasks; 'task' commands operate"
        " on a different store."
    ),
    examples=("snow-agent agent sessions list",),
    next_steps=("snow-agent agent sessions show SESSION_ID",),
    subcommands=(AGENT_SESSIONS_CREATE, AGENT_SESSIONS_LIST, AGENT_SESSIONS_SHOW,
                 AGENT_SESSIONS_SEND, AGENT_SESSIONS_WATCH, AGENT_SESSIONS_STOP,
                 AGENT_SESSIONS_DELETE),
)
