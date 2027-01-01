"""Declarations of the ``agent`` command tree and its model-side commands:
``providers``, ``setup``, ``models``, ``chat`` and ``run``. The sibling
modules own rules, Buddies, search and sessions sub-families.
"""

from __future__ import annotations

from .agent_buddies import AGENT_BUDDIES
from .agent_rules import AGENT_RULES
from .agent_search import AGENT_SEARCH
from .agent_sessions import AGENT_SESSIONS
from .agent_worktrees import AGENT_WORKTREE
from .types import ArgDecl, CommandDecl, _flag, _leaf, _value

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
        " when the endpoint has no listing route). Custom endpoints use listed"
        " thinking levels or matching model IDs. A manual_effort option means"
        " unverified levels are available only by explicit choice."
        " With --dry-run, reports the"
        " discovered models without writing models.yaml; otherwise atomically"
        " merges the provider section into models.yaml (POSIX mode 0600)."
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
        " name, reasoning, reasoning_options, context_window}]}."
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
        " provider section to models.yaml (POSIX mode 0600)."
    ),
    next_steps=(
        "snow-agent agent models",
        "snow-agent agent run 'Summarize notes/ and write summary.md' --json",
    ),
)

AGENT_MODELS = _leaf(
    path=("agent", "models"),
    summary="List the configured agent models (offline).",
    usage="snow-agent agent models [--config PATH]",
    details=(
        "Reads only the model configuration metadata: selection id, provider,"
        " protocol, upstream model id, reasoning levels and the saved default."
        " reasoning_unverified=true marks manual levels without confirmed endpoint support."
        " Provider model"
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
        " model, reasoning, reasoning_levels, default_reasoning, context_window,"
        " default}], config_path}."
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
        "snow-agent agent run 'Summarize notes/ and write summary.md' --json",
        "snow-agent agent chat",
    ),
)

AGENT_CHAT = _leaf(
    path=("agent", "chat"),
    summary="Open the interactive agent TUI with an explicit configuration.",
    usage=(
        "snow-agent agent chat [--config PATH] [--model ID] [--cwd PATH]"
        " [--worktree NAME [--worktree-base REF]] [--continue | --session ID]"
    ),
    details=(
        "Starts the same TUI as running 'snow-agent' with no arguments, with an"
        " explicit model configuration, model id and workspace. Each turn loads global"
        " and matching directory rules from 'agent rules' into the main chat context."
        " Needs an"
        " interactive terminal; non-interactive callers (or --json /"
        " --no-input) get a structured error pointing at 'agent run' and"
        " 'agent setup'. The model works in the workspace with the Glob,"
        " Grep, Read, Write and Edit file tools plus Bash shell execution"
        " (commands run with the workspace as the working directory, without"
        " per-call approval), and it can read web pages with WebFetch and"
        " search the web with WebSearch (through the providers configured"
        " with 'agent search'). HistorySearch and HistoryRead let the main model"
        " verify past evidence within this session in both Auto and Plan modes."
        " Press ctrl+v to paste a PNG for an image-capable model. Snow compresses"
        " each image as needed. Left/right select a whole image and backspace"
        " or delete removes it. Sent images are saved with the session."
        " Subagent runs isolated sessions with roles"
        " from the config directory's subagent/<role>/config.yaml. A turn runs"
        " until the model gives its final"
        " answer or fails - there is no per-turn request limit - and stopping"
        " a turn (ctrl+c) also interrupts its running command and cuts off"
        " a web call in flight. Ctrl+C also cancels active subagents from any"
        " turn. A running turn accepts mid-turn steering:"
        " enter submits the draft as a steer, restarting an unfinished model"
        " response with the correction or waiting for an active tool batch to finish,"
        " ctrl+n queues the draft for after the turn, ctrl+p promotes the"
        " oldest queued item to steer, '/steer' and '/queue' are the slash"
        " equivalents, and ctrl+c keeps every pending item while stopping"
        " the turn (session input control, unrelated to the delegated-task"
        " queue). Each finished"
        " turn lists the files it created or modified as 'path (change)'."
        " Every finished turn is persisted into this machine's built-in agent"
        " session store (sessions/<id>.jsonl indexed by agent_sessions.sqlite3 in the"
        " configuration directory, entirely separate from delegated-task"
        " storage). A model quota wait saves the pending request and its tool results."
        " With"
        " --continue the most recently updated session of the workspace"
        " resumes, with --session ID one specific session resumes (the"
        " session's own workspace applies unless --cwd names exactly that"
        " directory). All chats run in independent hosts. Switching sessions or closing"
        " the terminal leaves work running. --session reconnects to the full chat UI."
        " Leaving a running chat via ctrl+d or /exit offers to keep it"
        " running in the background (y) or stop and quit (ctrl+c)."
        " Inside the TUI, '/model' opens a model picker grouped"
        " by provider and, for models with reasoning options, a"
        " thinking-intensity picker; switching models preserves the current"
        " conversation history. Use left/right on the model list to change tabs"
        " and ctrl+f or * to toggle a favorite. Use '/connect' or '/provider' to open"
        " provider setup. Use left/right"
        " on the provider list to switch between LLM, Web Search and Decision model."
        " Use tab to move between fields. LLM saves a provider (catalog pick or custom"
        " endpoint) into the models.yaml this session loaded, refreshes the"
        " '/model' list and protects the config file and new key paths, then"
        " switches the running session to the chosen model and thinking"
        " intensity (same conversation history; a failed switch keeps the"
        " current model) and remembers that choice as the default for new"
        " sessions. Web Search lets you add or replace a masked key with enter,"
        " set the default with d or remove a provider with ctrl+x. Each change"
        " takes effect in the running session. '/sessions' and '/resume' are"
        " equivalent: without an argument (or with 'all') they open a"
        " full-screen session browser listing both live running chats and"
        " saved history, and with an ID they switch directly to that session."
        " '/new' or '/clear' start a fresh unsaved session while everything"
        " already saved stays on disk."
        " After interruption, send a message or use '/retry' to continue from saved"
        " tool results. '/retry cancel' discards the unfinished turn. Cancelling"
        " a quota wait keeps the turn available for manual retry."
        " '/compact' summarizes earlier work while idle. At 80% context use, Snow"
        " tries automatically. '/usage' includes summary requests in session totals."
        " A scheduled request resumes automatically when its saved session is opened."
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
        " pick a provider from the bundled curated mainstream provider"
        " directory (opens instantly without waiting for the network;"
        " models.dev loads in the background and the filter also finds other"
        " catalog providers) or a custom endpoint, confirm the base URL and"
        " API key, fetch the provider's model list, choose the thinking"
        " intensity for models that offer levels, and save it to models.yaml;"
        " quitting that wizard exits with code 0."
    ),
    options=(
        _value("--config", "PATH", "Path to a models.yaml file; overrides the default location."),
        _value(
            "--model",
            "ID",
            "Model configuration id to start with (default: default_model or the first entry)."
            " A new session on that default also restores default_thinking"
            " when the model still offers it.",
        ),
        _value(
            "--cwd",
            "PATH",
            "Workspace directory the file tools operate in (default: the current directory).",
        ),
        _value(
            "--worktree",
            "NAME",
            "Create or attach a Snow-managed isolated git worktree named NAME and"
            " run this session in it. Cannot be combined with --session.",
        ),
        _value(
            "--worktree-base",
            "REF",
            "Base git ref for a new --worktree checkout (default: HEAD; requires --worktree).",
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
        ("rules_config_invalid", "Check rules.yaml and retry the chat turn."),
        ("invalid_workspace", "The --cwd path is not an existing directory."),
        (
            "invalid_arguments",
            "Conflicting flags such as --continue with --session,"
            " --worktree-base without --worktree, or --worktree with --session.",
        ),
        ("worktree_not_git", "The --cwd path is not inside a git repository."),
        (
            "worktree_not_found",
            "The requested --worktree does not exist when --continue is used.",
        ),
        (
            "worktree_conflict",
            "The existing worktree conflicts with the requested --worktree-base or branch.",
        ),
        (
            "worktree_missing",
            "The saved session's managed worktree directory no longer exists.",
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
            "Tool batch processing failed during a chat turn;"
            " the TUI renders the failure and re-enables input.",
        ),
    ),
    side_effects=(
        "Every finished turn is written to the built-in agent session store"
        " (sessions/<id>.jsonl indexed by agent_sessions.sqlite3 under the"
        " configuration directory) and"
        " holds an exclusive lock file for the session while it runs; the"
        " first-run setup writes models.yaml (and caches the provider"
        " catalog) under the configuration directory. The interactive session"
        " itself may write workspace files and run shell commands."
    ),
    next_steps=("snow-agent agent run 'Summarize notes/ and write summary.md' --json",),
)

AGENT_RUN = _leaf(
    path=("agent", "run"),
    summary="Run one foreground agent task or goal loop and print the final answer.",
    usage=(
        "snow-agent agent run [PROMPT] [--goal [--check CMD]...]"
        " [--config PATH] [--model ID] [--reasoning LEVEL] [--cwd PATH]"
        " [--worktree NAME [--worktree-base REF]] [--continue | --session ID]"
        " [--steer-socket PATH] [--timeout DURATION]"
    ),
    details=(
        "Pass one quoted prompt or redirect UTF-8 text on stdin. An explicit"
        " prompt takes precedence. Without one, both modes read non-terminal"
        " stdin through EOF. Use -- before a prompt starting with a dash."
        " Goal-specific options require --goal."
        ' With --steer-socket, send one JSON line {"type":"steer","text":"..."}'
        ' per local connection during a running turn. A reply of {"ok":true}'
        " confirms inbox delivery. This option cannot be combined with --goal."
        " Consumes the same turn events as the TUI but renders only the final"
        " answer and the files the turn changed. The model has the Glob, Grep,"
        " Read, Write and Edit file tools plus Bash shell execution with the"
        " workspace as the working directory (no per-call approval), and it"
        " can read web pages with WebFetch and search the web with WebSearch"
        " (through the providers configured with 'agent search'); a turn"
        " runs until the model gives its final answer or fails - there is no"
        " per-turn request limit - and an interruption terminates the running"
        " command and its process group and cuts off a web call in flight."
        " HistorySearch and HistoryRead retrieve past evidence in this session"
        " for the main model and Goal Worker only."
        " Subagent runs isolated sessions with configurable roles."
        " In a normal run, each main-session Bash command gets 600 seconds after"
        " background handoff. The model can set background_timeout up to 7200 seconds"
        " or use TaskStop to stop one command. BASH_DEFAULT_TIMEOUT_MS and"
        " BASH_MAX_TIMEOUT_MS can raise these limits. Completion and timeout results"
        " return to the model before run prints the final reply."
        " --timeout is a wall-clock budget shared by the whole ordinary run,"
        " including model recovery, background waits and continuation turns."
        " At expiry, Snow starts cleanup and returns the latest committed reply"
        " if available. Leave time for cleanup and output before an external deadline."
        " With --session ID or --continue alone, run"
        " resumes a pending model request while respecting its saved deadline."
        " For an interrupted turn, run continues from saved tool results and"
        " treats an optional prompt as additional instructions."
        " Recovery waits are reported on stderr. --goal opens an iterative goal loop:"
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
        " (no file, Git or check progress, or an identical failure fingerprint)"
        " and --max-duration of accumulated active time (model recovery waits"
        " are excluded). Stopping budgets are"
        " failures with a goal_* error carrying the full goal snapshot in"
        " details.goal; resume later via 'agent chat --session ID'."
        " Every finished worker turn is persisted into this machine's built-in"
        " agent session store (sessions/<id>.jsonl indexed by agent_sessions.sqlite3 in the"
        " configuration directory, entirely separate from delegated-task"
        " storage). A model quota wait saves the pending request and its tool results."
        " With"
        " --continue the most recently updated session of the workspace"
        " resumes, with --session ID one specific session resumes (the"
        " session's own workspace applies unless --cwd names exactly that"
        " directory); one session can only be open in one process at a time."
        " Sessions created here and in 'agent chat' are fully interchangeable."
        " The files list includes workspace changes from Write, Edit, Bash"
        " and subprocesses, including untracked files. Each Bash call is"
        " observed right before it starts and after it exits, so edits made"
        " by other processes between calls are not counted. Bounded scans skip"
        " ignored paths, .git and symlinks and may miss changes in large trees."
        " Text output is the answer, then"
        " 'files:' with one '  <path> (<change>)' line per changed file in"
        " first-observed order, or 'no files changed' when the turn made none,"
        " then a compact 'usage: ...' token summary line when the provider"
        " reported streaming usage, and a final 'session: <id>' line naming"
        " the saved session."
        " --json mode carries exactly one result object; failed or cancelled"
        " turns return the error envelope with the same files list in"
        " details.files."
    ),
    arguments=(
        ArgDecl(
            "PROMPT",
            "Task or goal text. In single-turn mode, '/<skill-name> ARGS' loads"
            " a discovered skill for this turn. Omit to read stdin or resume"
            " a pending request with --session or --continue.",
            required=False,
        ),
    ),
    options=(
        _value(
            "--steer-socket",
            "PATH",
            "Local Unix socket (POSIX, 0600) or private loopback TCP endpoint"
            " (Windows) for live instructions.",
        ),
        _value("--timeout", "DURATION", "Wall-clock time to work before cleanup (ordinary run)."),
        _value(
            "--reasoning", "LEVEL",
            "Thinking level for this task or goal worker, from agent models reasoning_levels."
            " Does not change the saved model default.",
        ),
        _flag(
            "--goal",
            "Use the prompt as an iterative goal. Run worker rounds until"
            " the checks and the independent reviewer"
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
            " A new session on that default also restores default_thinking"
            " when the model still offers it.",
        ),
        _value(
            "--cwd",
            "PATH",
            "Workspace directory the file tools operate in (default: the current directory).",
        ),
        _value(
            "--worktree",
            "NAME",
            "Create or attach a Snow-managed isolated git worktree named NAME and"
            " run this task in it (kept on finish). Cannot be combined with --session.",
        ),
        _value(
            "--worktree-base",
            "REF",
            "Base git ref for a new --worktree checkout (default: HEAD; requires --worktree).",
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
        "snow-agent agent run 'Summarize notes/ and write summary.md' --json",
        "snow-agent agent run --config ./llm/models.yaml --model gpt-6-luna"
        " 'List the markdown files under notes/'",
        "snow-agent agent run --json < task.md",
        "snow-agent agent run --continue 'Then summarize what you changed' --json",
        "snow-agent agent run --session s-9a1b2c3d4e5f6071 --json",
        "snow-agent agent run 'make pytest -q pass for tests/test_new.py' --goal"
        " --check 'pytest -q tests/test_new.py' --json",
        "snow-agent agent run --goal --check 'test -s summary.md' --no-review < task.md",
    ),
    output=(
        "stdout: the final answer, then 'files:' with '  <path> (<change>)'"
        " rows or 'no files changed', then a 'usage: ...' line when the"
        " provider reported usage, then 'session: <id>' (text mode; goal"
        " success also prints a 'goal: achieved (k/N rounds, Ts)' line and the"
        " final round's check and review summary; when running in a managed"
        " worktree, appends a 'worktree: ...' summary and cleanup hint);"
        " --json: {schema_version, ok, session_id, model:{id, provider,"
        " model}, reply, files:[{path, change}], usage:{input_tokens,"
        " output_tokens, total_tokens, cached_input_tokens,"
        " cache_creation_input_tokens, reasoning_tokens, requests,"
        " provider_reported, context_tokens, context_window,"
        " context_percent, context_source, summary:{requests, token counts,"
        " provider_reported}}} plus deadline_reached:true when --timeout"
        " ends the run with a committed reply, model_fallback_from"
        " when the saved session's model is no longer configured, and"
        " worktree:{name, path, branch, origin_repo_root, base_commit, dirty,"
        " ahead_commits} when running in a managed worktree; goal runs"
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
        ("invalid_task_input", "The task text is empty or unreadable."),
        ("invalid_duration", "Use a positive finite duration for --timeout."),
        ("agent_run_timeout", "The deadline expired before a reply was committed."),
        ("invalid_reasoning", "The requested reasoning level is unavailable for the model."),
        ("model_recovery_pending", "The session has a pending model request."),
        ("model_recovery_not_found", "The selected session has no pending model request."),
        ("model_quota_exhausted", "The provider requires funds or a spending limit change."),
        ("model_rate_limited", "The model request is paused after provider quota or rate limits."),
        (
            "invalid_arguments",
            "Missing prompt outside pending request recovery, an empty goal,"
            " a goal-only option was used outside --goal, --no-review came without --check, a"
            " goal budget is invalid or out of range, --worktree-base was given without"
            " --worktree, --worktree was combined with --session, or both --continue and"
            " --session were given.",
        ),
        ("worktree_not_git", "The --cwd path is not inside a git repository."),
        (
            "worktree_not_found",
            "The requested --worktree does not exist when --continue is used.",
        ),
        (
            "worktree_conflict",
            "The existing worktree conflicts with the requested --worktree-base or branch.",
        ),
        (
            "worktree_missing",
            "The saved session's managed worktree directory no longer exists.",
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
        ("model_context_overflow", "Context rejected. Reduce input or use a larger window."),
        ("turn_in_progress", "A turn is already running in this session."),
        (
            "turn_cancelled",
            "The turn was cancelled before an answer; the changed files are in"
            " the error details (details.files).",
        ),
        ("model_auth_failed", "The provider endpoint rejected the credentials."),
        ("model_rate_limited", "The provider endpoint rate limited the request."),
        (
            "model_request_failed",
            "The model request failed, for example before a response was established.",
        ),
        (
            "model_certificate_verification_failed",
            "The endpoint's TLS certificate could not be verified. It is not retried;"
            " details.cause and details.verify_code name the failure.",
        ),
        (
            "model_stream_interrupted",
            "Reading the model response was interrupted, or the stream ended without"
            " a completion signal. The turn retries a short transport budget first.",
        ),
        (
            "model_response_truncated",
            "Three consecutive responses reached the output limit. Lower --reasoning"
            " or split the task. See details.stop_reason and details.output_tokens.",
        ),
        (
            "model_empty_response",
            "The model ended without text or tool calls. Check details.stop_reason"
            " and details.output_tokens.",
        ),
        (
            "model_request_timeout",
            "The provider stopped sending data for longer than the stall timeout.",
        ),
        (
            "tool_execution_failed",
            "Tool batch processing failed; the turn stopped with the"
            " conversation restored and the changed files in details.files.",
        ),
    ),
    side_effects=(
        "The model can write files and run Bash commands with your permissions."
        " The files list covers the workspace only. Every finished turn is written to the"
        " built-in agent session store (sessions/<id>.jsonl indexed by agent_sessions.sqlite3"
        " under the configuration directory) and holds an exclusive lock file for the"
        " session while it runs. WebFetch and WebSearch contact the URLs the"
        " model names and the configured search provider with the search"
        " keywords."
    ),
    next_steps=("snow-agent agent chat",),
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
        " The main model can use HistorySearch and HistoryRead to check original"
        " evidence in this session even after context compression."
        " Subagent runs isolated sessions with roles from the configuration"
        " directory's subagent/<role>/config.yaml. A"
        " turn runs until the model gives its final answer or fails"
        " (no per-turn request limit). Turn results list the files the turn"
        " created or modified as 'path (change)', and every finished turn is"
        " persisted into the built-in agent session store"
        " (sessions/<id>.jsonl indexed by agent_sessions.sqlite3,"
        " separate from delegated-task storage);"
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
        AGENT_RULES,
        AGENT_BUDDIES,
        AGENT_SEARCH,
        AGENT_SESSIONS,
        AGENT_WORKTREE,
        AGENT_CHAT,
        AGENT_RUN,
    ),
)
