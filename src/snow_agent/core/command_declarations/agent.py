"""Agent command declarations."""

from __future__ import annotations

from ..search_providers import supported_provider_ids
from .types import ArgDecl, CommandDecl, _flag, _leaf, _value

#: The connected search providers, rendered into the help so the list follows
#: the provider components instead of being maintained by hand.
_SEARCH_IDS = ", ".join(supported_provider_ids())
_SEARCH_ADD = "snow-agent agent search add --provider ID --api-key-stdin"

AGENT_PROVIDERS = _leaf(
    path=("agent", "providers"),
    summary="List model providers from the models.dev catalog.",
    usage="snow-agent agent providers [--filter QUERY] [--refresh]",
    details=(
        "Loads the models.dev provider catalog (cached under the configuration"
        " directory for offline reuse; --refresh forces a fresh download and"
        " SNOW_AGENT_CATALOG_URL overrides the endpoint) and lists every"
        " provider that exposes an API base URL. Use the returned provider id"
        " with 'snow-agent agent setup --provider ID --api-key-stdin'."
    ),
    options=(
        _value(
            "--filter",
            "QUERY",
            "Case-insensitive substring matched against provider id or display name.",
        ),
        _flag(
            "--refresh",
            "Force a fresh download of the provider catalog instead of using the cache.",
        ),
    ),
    examples=(
        "snow-agent agent providers",
        "snow-agent agent providers --filter zhipu --json",
    ),
    output=(
        "stdout: one line per provider (id, name, protocol, base_url, env_var);"
        " --json: {schema_version, ok, count, providers:[{id, name, protocol,"
        " api_base, env_var, doc_url}]}."
    ),
    errors=(
        (
            "provider_catalog_unavailable",
            "The provider catalog could not be downloaded and no cached copy exists.",
        ),
    ),
    side_effects=(
        "Downloads and caches provider-catalog.json under the user configuration"
        " directory when the cache is missing or stale."
    ),
    next_steps=(
        "snow-agent agent setup --provider zhipu --api-key-stdin",
        "snow-agent agent setup --provider zhipu --api-key-stdin --dry-run --json",
    ),
)

AGENT_SETUP = _leaf(
    path=("agent", "setup"),
    summary="Configure a model provider non-interactively, fetch its models and save models.yaml.",
    usage=(
        "snow-agent agent setup --provider ID [--base-url URL]"
        " [--protocol openai|anthropic] [--name NAME] [--default-model MODEL]"
        " [--config PATH] [--api-key-stdin | --api-key-file PATH] [--dry-run]"
    ),
    details=(
        "Non-interactive equivalent of the first-run TUI setup wizard. Resolves"
        " --provider ID against the models.dev catalog (exact first, then"
        " case-insensitively) to prefill base_url, protocol and display name;"
        " with --base-url URL that equals a catalog provider's API base, the"
        " provider's model metadata still applies while the given slug stays"
        " the display name (any other URL configures a custom endpoint). The"
        " API key is read from standard input (--api-key-stdin)"
        " or referenced from a key file (--api-key-file PATH); secrets are never"
        " accepted as command-line arguments and never appear in output or logs."
        " Connects to the provider's model listing endpoint (enriched with"
        " catalog reasoning metadata, falling back to the catalog model list"
        " when the endpoint has no listing route). With --dry-run, reports the"
        " discovered models without writing models.yaml; otherwise atomically"
        " merges the provider section into models.yaml (mode 0600)."
    ),
    options=(
        _value(
            "--provider",
            "ID",
            "Catalog provider id (from 'agent providers') or a custom provider slug.",
            required=True,
        ),
        _value(
            "--base-url",
            "URL",
            "API base URL (HTTPS, or plain HTTP for loopback hosts). Defaults to"
            " the catalog provider's base URL; required for custom endpoints.",
        ),
        _value(
            "--protocol",
            "PROTOCOL",
            "Protocol: openai or anthropic. Defaults to the catalog provider's"
            " protocol, or openai for custom endpoints.",
        ),
        _value(
            "--name",
            "NAME",
            "Optional display label for the provider.",
        ),
        _value(
            "--default-model",
            "MODEL",
            "Model id to set as default_model (bare upstream id or"
            " '<provider>/<model>'). Defaults to the first discovered model.",
        ),
        _value(
            "--config",
            "PATH",
            "Path to a models.yaml file; overrides the default location.",
        ),
        _flag(
            "--api-key-stdin",
            "Read the single-line API key from standard input.",
        ),
        _value(
            "--api-key-file",
            "PATH",
            "Path to a file holding the single-line API key (saved as"
            " api_key_file instead of inline api_key).",
        ),
        _flag(
            "--dry-run",
            "Fetch and list the provider's models without writing models.yaml.",
        ),
    ),
    examples=(
        "snow-agent agent setup --provider zhipu --api-key-stdin",
        "snow-agent agent setup --provider zhipu --api-key-stdin --dry-run --json",
        "snow-agent agent setup --provider zhipu --default-model glm-4.7 --api-key-stdin --json",
        "snow-agent agent setup --provider my-vllm --protocol openai"
        " --base-url http://127.0.0.1:8000/v1 --api-key-stdin",
    ),
    output=(
        "stdout: provider summary, discovered models and saved config path;"
        " --json: {schema_version, ok, saved, config_path, provider:{id, name,"
        " protocol, base_url}, default_model, source, models:[{id, selection_id,"
        " name, reasoning, reasoning_options}]}."
    ),
    errors=(
        ("invalid_provider_id", "The --provider value is not a valid provider slug."),
        (
            "provider_not_found",
            "The provider is not in the catalog and no --base-url was given.",
        ),
        (
            "provider_catalog_unavailable",
            "The provider catalog could not be loaded to resolve the provider.",
        ),
        (
            "model_protocol_unsupported",
            "The --protocol value is not openai or anthropic.",
        ),
        (
            "model_config_invalid",
            "The base URL or existing models.yaml is invalid.",
        ),
        (
            "model_api_key_invalid",
            "No valid single-line API key was provided via stdin or --api-key-file.",
        ),
        (
            "model_auth_failed",
            "The provider endpoint rejected the credentials while listing models.",
        ),
        (
            "model_rate_limited",
            "The provider endpoint rate limited the model listing request.",
        ),
        (
            "model_request_failed",
            "The provider endpoint could not be reached and no catalog fallback exists.",
        ),
        ("model_list_empty", "The provider endpoint returned no models."),
        (
            "model_not_found",
            "The requested --default-model is not served by the provider.",
        ),
    ),
    side_effects=(
        "Contacts the provider's model listing endpoint (and the models.dev"
        " catalog when needed). Unless --dry-run is set, atomically writes the"
        " provider section to models.yaml (mode 0600)."
    ),
    next_steps=(
        "snow-agent agent models",
        "snow-agent agent run --task 'Summarize notes/ and write summary.md' --json",
    ),
)

AGENT_MODELS = _leaf(
    path=("agent", "models"),
    summary="List the configured agent models (offline).",
    usage="snow-agent agent models [--config PATH]",
    details=(
        "Reads only the model configuration metadata: selection id, provider,"
        " protocol, upstream model id and the default flag. Provider model"
        " ids are namespaced as '<provider id>/<model id>'. Key files are"
        " not read and no network access happens."
    ),
    options=(
        _value("--config", "PATH", "Path to a models.yaml file; overrides the default location."),
    ),
    examples=(
        "snow-agent agent models",
        "snow-agent agent models --json",
        "snow-agent agent models --config ./llm/models.yaml",
    ),
    output=(
        "stdout: one line per model (id, provider, protocol, upstream model id,"
        " default marker) plus the config path; --json:"
        " {schema_version, ok, models:[{id, provider, provider_name, protocol,"
        " model, reasoning, default}], config_path}."
    ),
    errors=(
        ("model_config_missing", "No models.yaml exists at the resolved location."),
        (
            "model_config_invalid",
            "The models.yaml is not valid YAML or an entry is malformed.",
        ),
        ("model_config_empty", "The models.yaml defines no models."),
    ),
    side_effects="None; reads the model configuration file only.",
    next_steps=(
        "snow-agent agent run --task 'Summarize notes/ and write summary.md' --json",
        "snow-agent agent chat",
    ),
)

AGENT_CHAT = _leaf(
    path=("agent", "chat"),
    summary="Open the interactive agent TUI with an explicit configuration.",
    usage=(
        "snow-agent agent chat [--config PATH] [--model ID] [--cwd PATH]"
        " [--continue | --session ID]"
    ),
    details=(
        "Starts the same TUI as running 'snow-agent' with no arguments, with an"
        " explicit model configuration, model id and workspace. Needs an"
        " interactive terminal; non-interactive callers (or --json /"
        " --no-input) get a structured error pointing at 'agent run' and"
        " 'agent setup'. The model works in the workspace with the Glob,"
        " Grep, Read, Write and Edit file tools plus Bash shell execution"
        " (commands run with the workspace as the working directory, without"
        " per-call approval), and it can read web pages with WebFetch and"
        " search the web with WebSearch (through the providers configured"
        " with 'agent search'). Subagent runs isolated sessions with roles"
        " from the config directory's subagent/<role>/config.yaml. A turn runs"
        " until the model gives its final"
        " answer or fails - there is no per-turn request limit - and stopping"
        " a turn (ctrl+c) also interrupts its running command and cuts off"
        " a web call in flight. Ctrl+C also cancels active subagents from any"
        " turn. A running turn accepts mid-turn steering:"
        " enter submits the draft as a steer the loop injects at its next"
        " safe step boundary (never mid-stream, never inside a tool batch),"
        " ctrl+n queues the draft for after the turn, ctrl+p promotes the"
        " oldest queued item to steer, '/steer' and '/queue' are the slash"
        " equivalents, and ctrl+c keeps every pending item while stopping"
        " the turn (session input control, unrelated to the delegated-task"
        " queue). Each finished"
        " turn lists the files it created or modified as 'path (change)'."
        " Every finished turn is persisted into this machine's built-in agent"
        " session store (a dedicated agent_sessions.sqlite3 in the"
        " configuration directory, entirely separate from delegated-task"
        " storage); a failed or cancelled turn writes nothing. With"
        " --continue the most recently updated session of the workspace"
        " resumes, with --session ID one specific session resumes (the"
        " session's own workspace applies unless --cwd names exactly that"
        " directory); one session can only be open in one process at a time."
        " Inside the TUI, '/model' opens a model picker grouped"
        " by provider and, for models with reasoning options, a"
        " thinking-intensity picker; switching models preserves the current"
        " conversation history. '/connect' runs the same guided setup as a"
        " modal wizard: it saves another provider (catalog pick or custom"
        " endpoint) into the models.yaml this session loaded, refreshes the"
        " '/model' list and protects the config file and new key paths, while"
        " the current model and conversation stay untouched until the user"
        " switches. '/search' manages the WebSearch providers (list, add a"
        " credential behind a masked input, set the default, remove) and"
        " takes effect in the running session. '/sessions' lists saved"
        " sessions, '/resume [ID]' switches to a saved session (a bounded"
        " inline picker without an argument) and '/new' or '/clear' start a"
        " fresh unsaved session while everything already saved stays on disk."
        " '/goal' runs an iterative goal loop inside the chat"
        " ('/goal [--check CMD]... [--max-rounds N] [--max-stalls N]"
        " [--max-duration DUR] [--check-timeout SEC] [--no-review] OBJECTIVE',"
        " plus '/goal status', '/goal pause', '/goal resume"
        " [--max-rounds N] [--max-stalls N] [--max-duration DUR] [NOTE...]'"
        " and '/goal clear'): each round is one worker turn followed by the"
        " checks and the same independent read-only reviewer as"
        " 'agent run --goal', plain text typed while the loop runs becomes"
        " steering for the next round, and ctrl+c pauses the loop (all round"
        " progress and budget state kept) instead of losing it."
        " '/help' lists the slash commands and any other"
        " '/' input is sent to the model as regular text. On the first run,"
        " when no model configuration exists yet, a guided setup runs first:"
        " pick a provider from the models.dev catalog (or a custom endpoint),"
        " confirm the base URL and API key, fetch the provider's model list"
        " and save it to models.yaml; quitting that wizard exits with code 0."
    ),
    options=(
        _value("--config", "PATH", "Path to a models.yaml file; overrides the default location."),
        _value(
            "--model",
            "ID",
            "Model configuration id to start with (default: default_model or the first entry)."
            " A new session on that default also restores default_thinking when the model still offers it.",
        ),
        _value(
            "--cwd",
            "PATH",
            "Workspace directory the file tools operate in (default: the current directory).",
        ),
        _flag(
            "--continue",
            "Resume the workspace's most recently updated saved session.",
        ),
        _value(
            "--session",
            "ID",
            "Resume the saved session with this id (s-<16 hex> from"
            " 'agent sessions list').",
        ),
    ),
    examples=(
        "snow-agent agent chat",
        "snow-agent agent chat --config ./llm/models.yaml --cwd /workspace/repo",
        "snow-agent agent chat --continue",
    ),
    output="stdout and stderr: the interactive TUI (no structured output).",
    errors=(
        (
            "agent_chat_not_interactive",
            "The terminal is not interactive or --json/--no-input was requested.",
        ),
        ("model_config_missing", "No models.yaml exists at the resolved location."),
        (
            "model_config_invalid",
            "The models.yaml is not valid YAML or an entry is malformed.",
        ),
        ("model_not_found", "The --model id is not defined in the configuration."),
        (
            "provider_catalog_unavailable",
            "The guided setup could not load the provider catalog (no network and no cached copy).",
        ),
        ("invalid_workspace", "The --cwd path is not an existing directory."),
        (
            "invalid_arguments",
            "Both --continue and --session were given.",
        ),
        (
            "session_not_found",
            "The --session id is unknown or the workspace has no saved"
            " session for --continue.",
        ),
        (
            "session_cwd_mismatch",
            "The --session id names a session bound to a different workspace"
            " than the --cwd value.",
        ),
        (
            "session_in_use",
            "Another running process holds that session.",
        ),
        (
            "session_store_version_too_new",
            "The session store on disk was written by a newer snow-agent"
            " build.",
        ),
        (
            "session_corrupt",
            "A stored session record is damaged.",
        ),
        (
            "tool_execution_failed",
            "A workspace tool call raised unexpectedly during a chat turn;"
            " the TUI renders the failure and re-enables input.",
        ),
    ),
    side_effects=(
        "Every finished turn is written to the built-in agent session store"
        " (agent_sessions.sqlite3 under the configuration directory) and"
        " holds an exclusive lock file for the session while it runs; the"
        " first-run setup writes models.yaml (and caches the provider"
        " catalog) under the configuration directory. The interactive session"
        " itself may write workspace files and run shell commands."
    ),
    next_steps=("snow-agent agent run --task 'Summarize notes/ and write summary.md' --json",),
)

AGENT_RUN = _leaf(
    path=("agent", "run"),
    summary="Run one foreground agent task or goal loop and print the final answer.",
    usage=(
        "snow-agent agent run (--task TEXT | --goal TEXT [--check CMD]...)"
        " [--config PATH] [--model ID] [--cwd PATH]"
        " [--continue | --session ID]"
    ),
    details=(
        "Consumes the same turn events as the TUI but renders only the final"
        " answer and the files the turn changed. The model has the Glob, Grep,"
        " Read, Write and Edit file tools plus Bash shell execution with the"
        " workspace as the working directory (no per-call approval), and it"
        " can read web pages with WebFetch and search the web with WebSearch"
        " (through the providers configured with 'agent search'); a turn"
        " runs until the model gives its final answer or fails - there is no"
        " per-turn request limit - and an interruption terminates the running"
        " command and its process group and cuts off a web call in flight."
        " Subagent runs isolated sessions with configurable roles."
        " --task runs the task and delivers any background results before"
        " returning the final reply. --goal opens an iterative goal loop:"
        " each round runs a worker turn and delivers its background results,"
        " then the verification decides"
        " whether to continue - every --check command must exit 0, and an"
        " independent read-only reviewer (Glob, Grep and Read only; a separate"
        " throwaway session that never joins this conversation or its history)"
        " re-checks the workspace against the goal unless --no-review. Failed"
        " checks short-circuit the reviewer"
        " and their trimmed diagnostics feed the next worker round; reviewer"
        " gaps do the same. Hard budgets stop the loop instead of spinning:"
        " --max-rounds worker rounds, --max-stalls consecutive stalled rounds"
        " (no file or check progress, or an identical failure fingerprint)"
        " and --max-duration of accumulated active time (paused time does not"
        " exist here: the loop runs to a terminal state). Stopping budgets are"
        " failures with a goal_* error carrying the full goal snapshot in"
        " details.goal; resume later via 'agent chat --session ID'."
        " Every finished worker turn is persisted into this machine's built-in"
        " agent session store (a dedicated agent_sessions.sqlite3 in the"
        " configuration directory, entirely separate from delegated-task"
        " storage); a failed or cancelled turn writes nothing. With"
        " --continue the most recently updated session of the workspace"
        " resumes, with --session ID one specific session resumes (the"
        " session's own workspace applies unless --cwd names exactly that"
        " directory); one session can only be open in one process at a time."
        " Sessions created here and in 'agent chat' are fully interchangeable."
        " Text output is the answer, then"
        " 'files:' with one '  <path> (<change>)' line per changed file in"
        " first-change order, or 'no files changed' when the turn made none,"
        " then a compact 'usage: ...' token summary line when the provider"
        " reported streaming usage, and a final 'session: <id>' line naming"
        " the saved session."
        " --json mode carries exactly one result object; failed or cancelled"
        " turns return the error envelope with the same files list in"
        " details.files."
    ),
    options=(
        _value(
            "--task",
            "TEXT",
            "Task text for exactly one agent turn (mutually exclusive with"
            " --goal). Text that starts with a discovered '/<skill-name>'"
            " loads that skill's instructions for the turn; the rest of the"
            " text is the task.",
        ),
        _value(
            "--goal",
            "TEXT",
            "Objective for an iterative goal loop (mutually exclusive with --task):"
            " worker rounds run until the checks and the independent reviewer"
            " accept the result or a budget stops the loop.",
        ),
        _value(
            "--check",
            "CMD",
            "Deterministic acceptance command run after each worker round (up to"
            " 10); all must exit 0 within --check-timeout for the goal to pass.",
            repeatable=True,
        ),
        _flag(
            "--no-review",
            "Skip the independent reviewer; requires at least one --check.",
        ),
        _value(
            "--max-rounds",
            "N",
            "Maximum worker rounds for --goal (1-50, default 8).",
        ),
        _value(
            "--max-stalls",
            "N",
            "Consecutive stalled rounds before --goal stops (1-10, default 2).",
        ),
        _value(
            "--max-duration",
            "DUR",
            "Maximum accumulated active time for --goal, e.g. 10m, 1h or"
            " seconds (10s-12h, default 30m).",
        ),
        _value(
            "--check-timeout",
            "SEC",
            "Per-check command timeout in seconds (1-600, default 120).",
        ),
        _value(
            "--reviewer-model",
            "ID",
            "Model id for the independent reviewer (default: the same model as"
            " the worker rounds).",
        ),
        _value("--config", "PATH", "Path to a models.yaml file; overrides the default location."),
        _value(
            "--model",
            "ID",
            "Model configuration id to run (default: default_model or the first entry)."
            " A new session on that default also restores default_thinking when the model still offers it.",
        ),
        _value(
            "--cwd",
            "PATH",
            "Workspace directory the file tools operate in (default: the current directory).",
        ),
        _flag(
            "--continue",
            "Resume the workspace's most recently updated saved session.",
        ),
        _value(
            "--session",
            "ID",
            "Resume the saved session with this id (s-<16 hex> from"
            " 'agent sessions list').",
        ),
    ),
    examples=(
        "snow-agent agent run --task 'Summarize notes/ and write summary.md' --json",
        "snow-agent agent run --config ./llm/models.yaml --model gpt-6-luna"
        " --task 'List the markdown files under notes/'",
        "snow-agent agent run --continue --task 'Then summarize what you changed' --json",
        "snow-agent agent run --goal 'make pytest -q pass for tests/test_new.py'"
        " --check 'pytest -q tests/test_new.py' --json",
        "snow-agent agent run --goal 'write summary.md from notes/'"
        " --check 'test -s summary.md' --no-review",
    ),
    output=(
        "stdout: the final answer, then 'files:' with '  <path> (<change>)'"
        " rows or 'no files changed', then a 'usage: ...' line when the"
        " provider reported usage, then 'session: <id>' (text mode; goal"
        " success also prints a 'goal: achieved (k/N rounds, Ts)' line and the"
        " final round's check and review summary);"
        " --json: {schema_version, ok, session_id, model:{id, provider,"
        " model}, reply, files:[{path, change}], usage:{input_tokens,"
        " output_tokens, total_tokens, cached_input_tokens,"
        " cache_creation_input_tokens, reasoning_tokens, requests,"
        " provider_reported, context_tokens, context_window,"
        " context_percent, context_source}} plus model_fallback_from"
        " when the saved session's model is no longer configured; goal runs"
        " add goal:{goal_id, status, stop_reason, current_round,"
        " rounds_completed, max_rounds, stalls, max_stalls, elapsed_seconds,"
        " max_duration_seconds, checks:[{command, exit_code, timed_out,"
        " passed, duration_ms, stdout_excerpt, stderr_excerpt, truncated}],"
        " review:{verdict, summary, gaps, evidence, parse_fallback} | null,"
        " rounds:[{round_no, files, checks, review, stalled, duration_ms,"
        " steering_applied}], pending_steering} on success (status achieved)"
        " and the same object with status failed in details.goal on failure."
    ),
    errors=(
        ("invalid_task_input", "The --task text is empty."),
        (
            "invalid_arguments",
            "--task and --goal were both given or neither, a goal-only option"
            " was used with --task, --no-review came without --check, a --goal"
            " budget value is invalid or out of range, or both --continue and"
            " --session were given.",
        ),
        (
            "goal_max_rounds_reached",
            "The goal loop used all --max-rounds worker rounds; the goal"
            " snapshot is in details.goal.",
        ),
        (
            "goal_max_stalls_reached",
            "The goal loop stalled for --max-stalls consecutive rounds;"
            " details.goal carries the progress.",
        ),
        (
            "goal_max_duration_reached",
            "The goal loop reached --max-duration of active time; details.goal"
            " carries the progress.",
        ),
        (
            "goal_reviewer_blocked",
            "The independent reviewer judged the goal blocked and needs a"
            " human decision; details.goal carries the verdict.",
        ),
        (
            "goal_reviewer_failed",
            "The reviewer round failed or could not produce a valid structured"
            " verdict twice in a row; details.goal carries the progress.",
        ),
        (
            "goal_cancelled",
            "Ctrl+C interrupted the goal loop: the running worker request,"
            " check process group or reviewer is stopped first and"
            " details.goal (status failed) carries the progress.",
        ),
        ("model_config_missing", "No models.yaml exists at the resolved location."),
        (
            "model_config_invalid",
            "The models.yaml is not valid YAML or an entry is malformed.",
        ),
        ("model_config_empty", "The models.yaml defines no models."),
        ("model_not_found", "The --model id is not defined in the configuration."),
        (
            "model_api_key_invalid",
            "The entry's key file is missing, blank or still contains a newline.",
        ),
        ("invalid_workspace", "The --cwd path is not an existing directory."),
        (
            "session_not_found",
            "The --session id is unknown or the workspace has no saved"
            " session for --continue.",
        ),
        (
            "session_cwd_mismatch",
            "The --session id names a session bound to a different workspace"
            " than the --cwd value.",
        ),
        (
            "session_in_use",
            "Another running process holds that session.",
        ),
        (
            "session_store_version_too_new",
            "The session store on disk was written by a newer snow-agent build.",
        ),
        (
            "session_persist_failed",
            "Writing the finished turn to the session store failed (disk full,"
            " permissions).",
        ),
        ("turn_in_progress", "A turn is already running in this session."),
        (
            "turn_cancelled",
            "The turn was cancelled before an answer; the changed files are in"
            " the error details (details.files).",
        ),
        ("model_auth_failed", "The provider endpoint rejected the credentials."),
        ("model_rate_limited", "The provider endpoint rate limited the request."),
        ("model_request_failed", "The model request failed before an answer."),
        (
            "model_stream_interrupted",
            "The response stream ended without a complete assistant message.",
        ),
        ("model_request_timeout", "The model response exceeded the request timeout."),
        (
            "tool_execution_failed",
            "A tool call raised unexpectedly; the turn stopped with the"
            " conversation restored and the changed files in details.files.",
        ),
    ),
    side_effects=(
        "The model can create and modify files inside the workspace directory"
        " via the Write and Edit tools and run shell commands there via the"
        " Bash tool; paths outside the workspace and .git, .env and configured"
        " key files are refused. Every finished turn is written to the"
        " built-in agent session store (agent_sessions.sqlite3 under the"
        " configuration directory) and holds an exclusive lock file for the"
        " session while it runs. WebFetch and WebSearch contact the URLs the"
        " model names and the configured search provider with the search"
        " keywords."
    ),
    next_steps=("snow-agent agent chat",),
)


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
        " consumption; --limit bounds how many of the most recent turns or"
        " messages are returned. This inspects the built-in agent's own"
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
        " active, turns:[{turn_no, model_id, thinking, user_preview,"
        " reply_preview, tool_call_count, files, created_at}]}}, plus"
        " messages:[{msg_index, turn_no, role, parts, created_at}] with"
        " --messages."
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


AGENT_SEARCH_LIST = _leaf(
    path=("agent", "search", "list"),
    summary="List the supported WebSearch providers and their configuration state.",
    usage="snow-agent agent search list",
    details=(
        "Lists every connected search provider with its configuration state and"
        " the default marker, plus any configured id this build cannot use."
        " Reads the search configuration (search.yaml in the configuration"
        " directory) metadata only: key files are not read and no network access"
        f" happens. Supported providers: {_SEARCH_IDS}."
    ),
    options=(),
    examples=("snow-agent agent search list", "snow-agent agent search list --json"),
    output=(
        "stdout: one line per provider (id, name, configured state, default"
        " marker) plus the config path; --json: {schema_version, ok,"
        " config_path, default_provider, providers:[{id, name, doc_url,"
        " configured, default, key_source}], unrecognized:[{id}]}."
    ),
    errors=(
        ("search_config_invalid", "The search.yaml is not valid YAML or is malformed."),
    ),
    side_effects="None; reads the search configuration file only.",
    next_steps=(_SEARCH_ADD, "snow-agent agent search default ID"),
)

AGENT_SEARCH_ADD = _leaf(
    path=("agent", "search", "add"),
    summary="Add or update a search provider's API credential.",
    usage=(
        "snow-agent agent search add --provider ID"
        " [--api-key-stdin | --api-key-file PATH]"
    ),
    details=(
        "Stores the API key of one WebSearch provider in search.yaml"
        " (configuration directory, mode 0600). The key is read from standard"
        " input (--api-key-stdin, saved inline) or referenced from a key file"
        " (--api-key-file PATH, saved as api_key_file); secrets are never"
        " accepted as command-line arguments and never appear in output or"
        " logs. Adding an existing provider id replaces its credential in"
        " place. No network access happens and the key is not verified"
        " against the provider. When exactly one provider ends up configured"
        " and no default is named, it becomes the default."
        f" Supported providers: {_SEARCH_IDS}."
    ),
    options=(
        _value(
            "--provider",
            "ID",
            "Search provider id (from 'agent search list').",
            required=True,
        ),
        _flag(
            "--api-key-stdin",
            "Read the single-line API key from standard input.",
        ),
        _value(
            "--api-key-file",
            "PATH",
            "Path to a file holding the single-line API key (saved as"
            " api_key_file instead of inline api_key).",
        ),
    ),
    examples=(
        _SEARCH_ADD,
        _SEARCH_ADD + " --json",
        "snow-agent agent search add --provider ID --api-key-file ./id.key --json",
    ),
    output=(
        "stdout: the saved provider and the default; --json: {schema_version,"
        " ok, config_path, default_provider, provider:{id, name, doc_url,"
        " configured, default, key_source}}."
    ),
    errors=(
        (
            "invalid_provider_id",
            "The --provider value is not a valid provider slug.",
        ),
        (
            "search_provider_unsupported",
            "The --provider id is not a connected search provider.",
        ),
        (
            "search_api_key_invalid",
            "No valid single-line API key was provided via stdin or --api-key-file.",
        ),
        (
            "invalid_arguments",
            "Both --api-key-stdin and --api-key-file were given.",
        ),
        ("search_config_invalid", "The existing search.yaml could not be parsed for merging."),
    ),
    side_effects=(
        "Atomically writes the provider entry to search.yaml (mode 0600) in the"
        " configuration directory."
    ),
    next_steps=(
        "snow-agent agent search list",
        "snow-agent agent search default ID",
        "snow-agent agent run --task 'Search the web for the latest httpx release notes'",
    ),
)

AGENT_SEARCH_DEFAULT = _leaf(
    path=("agent", "search", "default"),
    summary="Choose which configured search provider WebSearch tries first.",
    usage="snow-agent agent search default PROVIDER",
    details=(
        "Records PROVIDER as default_provider in search.yaml. WebSearch tries"
        " the default first and, when it fails with a service fault (rate"
        " limit, unreachable, rejected key, exhausted quota, server error),"
        " the remaining configured providers in turn. With a single provider"
        " configured it is the default automatically; no network access happens."
    ),
    arguments=(
        ArgDecl(
            name="PROVIDER",
            help="A configured search provider id (from 'agent search list').",
        ),
    ),
    examples=("snow-agent agent search default ID", "snow-agent agent search default ID --json"),
    output=(
        "stdout: the default provider; --json: {schema_version, ok,"
        " config_path, default_provider}."
    ),
    errors=(
        ("invalid_provider_id", "The PROVIDER value is not a valid provider slug."),
        ("search_provider_unsupported", "The PROVIDER id is not a connected search provider."),
        (
            "search_provider_not_configured",
            "The provider has no stored credential; configure it with 'agent search add'.",
        ),
        ("search_config_invalid", "The search.yaml could not be parsed for merging."),
    ),
    side_effects="Atomically rewrites search.yaml in the configuration directory.",
    next_steps=("snow-agent agent search list",),
)

AGENT_SEARCH_REMOVE = _leaf(
    path=("agent", "search", "remove"),
    summary="Delete a search provider's stored credential.",
    usage="snow-agent agent search remove PROVIDER",
    details=(
        "Deletes the provider entry from search.yaml. When the removed provider"
        " was the default and exactly one connected provider remains, that one"
        " becomes the default; otherwise the first remaining entry is used"
        " first. The key file of a removed entry is not deleted. No network"
        " access happens."
    ),
    arguments=(
        ArgDecl(name="PROVIDER", help="The configured search provider id to remove."),
    ),
    examples=("snow-agent agent search remove ID", "snow-agent agent search remove ID --json"),
    output=(
        "stdout: confirmation and the default provider; --json: {schema_version,"
        " ok, config_path, removed, default_provider}."
    ),
    errors=(
        ("invalid_provider_id", "The PROVIDER value is not a valid provider slug."),
        (
            "search_provider_not_configured",
            "No entry with this id is configured.",
        ),
        ("search_config_invalid", "The search.yaml could not be parsed for merging."),
    ),
    side_effects="Atomically rewrites search.yaml in the configuration directory.",
    next_steps=("snow-agent agent search list",),
)

AGENT_SEARCH = CommandDecl(
    path=("agent", "search"),
    summary="Configure the WebSearch providers of the built-in agent.",
    usage="snow-agent agent search SUBCOMMAND [OPTIONS]",
    details=(
        "The built-in agent's WebSearch tool searches through providers the"
        " user configures with their own API keys, stored in search.yaml in the"
        " configuration directory. List the supported providers, add or update"
        " a credential (the key on standard input or in a file), choose the"
        " default provider and remove one. Every command works non-interactively"
        " and prints a JSON object with --json. Viewing never reads key content"
        f" and no command accesses the network. Supported providers: {_SEARCH_IDS}."
    ),
    examples=("snow-agent agent search list",),
    next_steps=(_SEARCH_ADD,),
    subcommands=(AGENT_SEARCH_LIST, AGENT_SEARCH_ADD, AGENT_SEARCH_DEFAULT, AGENT_SEARCH_REMOVE),
)

AGENT = CommandDecl(
    path=("agent",),
    summary="Run the built-in agent against configured models and a workspace.",
    usage="snow-agent agent SUBCOMMAND [OPTIONS]",
    details=(
        "The built-in agent answers from one configured model and works inside"
        " one workspace directory with the Glob, Grep, Read, Write and Edit"
        " file tools plus Bash shell execution: the model can read files,"
        " create and modify existing files and run shell commands with the"
        " workspace as the working directory, all without per-call approval,"
        " and it reaches the web with WebFetch (read a page) and WebSearch"
        " (search through the providers configured with 'agent search')."
        " Subagent runs isolated sessions with roles from the configuration"
        " directory's subagent/<role>/config.yaml. A"
        " turn runs until the model gives its final answer or fails"
        " (no per-turn request limit). Turn results list the files the turn"
        " created or modified as 'path (change)', and every finished turn is"
        " persisted into the built-in agent session store"
        " (agent_sessions.sqlite3, separate from delegated-task storage);"
        " sessions can be listed, inspected, resumed (--continue / --session)"
        " and deleted under 'agent sessions'. The model configuration"
        " is resolved from --config, then SNOW_AGENT_CONFIG_DIR/models.yaml,"
        " then ~/.snow-agent/models.yaml; it holds manual 'models' entries and"
        " provider sections saved by 'agent setup' or the TUI setup wizard."
        " Non-interactive callers can list catalog providers with 'agent"
        " providers', configure a provider and fetch its models with 'agent"
        " setup --provider ID --api-key-stdin' (passing the key on stdin),"
        " configure WebSearch providers with 'agent search', and"
        " run tasks with 'agent run'. Running 'snow-agent' with no arguments"
        " opens this agent's TUI in an interactive terminal."
    ),
    subcommands=(
        AGENT_PROVIDERS,
        AGENT_SETUP,
        AGENT_MODELS,
        AGENT_SEARCH,
        AGENT_SESSIONS,
        AGENT_CHAT,
        AGENT_RUN,
    ),
)
