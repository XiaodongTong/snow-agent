"""Agent command declarations."""

from __future__ import annotations

from .types import CommandDecl, _flag, _leaf, _value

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
    usage="snow-agent agent chat [--config PATH] [--model ID] [--cwd PATH]",
    details=(
        "Starts the same TUI as running 'snow-agent' with no arguments, with an"
        " explicit model configuration, model id and workspace. Needs an"
        " interactive terminal; non-interactive callers (or --json /"
        " --no-input) get a structured error pointing at 'agent run' and"
        " 'agent setup'. The model works in the workspace with the Glob,"
        " Grep, Read, Write and Edit file tools plus Bash shell execution"
        " (commands run with the workspace as the working directory, without"
        " per-call approval), a turn runs until the model gives its final"
        " answer or fails - there is no per-turn request limit - and stopping"
        " a turn (ctrl+c) also interrupts its running command. Each finished"
        " turn lists the files it created or modified as 'path (change)'."
        " Inside the TUI, '/model' opens a model picker grouped"
        " by provider and, for models with reasoning options, a"
        " thinking-intensity picker; switching models preserves the current"
        " conversation history. '/connect' runs the same guided setup as a"
        " modal wizard: it saves another provider (catalog pick or custom"
        " endpoint) into the models.yaml this session loaded, refreshes the"
        " '/model' list and protects the config file and new key paths, while"
        " the current model and conversation stay untouched until the user"
        " switches. '/help' lists the slash commands and any other"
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
            "Model configuration id to start with (default: default_model or the first entry).",
        ),
        _value(
            "--cwd",
            "PATH",
            "Workspace directory the file tools operate in (default: the current directory).",
        ),
    ),
    examples=(
        "snow-agent agent chat",
        "snow-agent agent chat --config ./llm/models.yaml --cwd /workspace/repo",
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
            "tool_execution_failed",
            "A workspace tool call raised unexpectedly during a chat turn;"
            " the TUI renders the failure and re-enables input.",
        ),
    ),
    side_effects=(
        "None beyond the interactive session's own workspace writes and shell"
        " commands; the first-run setup writes models.yaml (and caches the"
        " provider catalog) under the configuration directory."
    ),
    next_steps=("snow-agent agent run --task 'Summarize notes/ and write summary.md' --json",),
)

AGENT_RUN = _leaf(
    path=("agent", "run"),
    summary="Run one foreground agent task and print the final answer.",
    usage="snow-agent agent run --task TEXT [--config PATH] [--model ID] [--cwd PATH]",
    details=(
        "Consumes the same turn events as the TUI but renders only the final"
        " answer and the files the turn changed. The model has the Glob, Grep,"
        " Read, Write and Edit file tools plus Bash shell execution with the"
        " workspace as the working directory (no per-call approval); a turn"
        " runs until the model gives its final answer or fails - there is no"
        " per-turn request limit - and an interruption terminates the running"
        " command and its process group. Text output is the answer, then"
        " 'files:' with one '  <path> (<change>)' line per changed file in"
        " first-change order, or 'no files changed' when the turn made none."
        " --json mode carries exactly one result object; failed or cancelled"
        " turns return the error envelope with the same files list in"
        " details.files."
    ),
    options=(
        _value("--task", "TEXT", "Task text for one agent turn.", required=True),
        _value("--config", "PATH", "Path to a models.yaml file; overrides the default location."),
        _value(
            "--model",
            "ID",
            "Model configuration id to run (default: default_model or the first entry).",
        ),
        _value(
            "--cwd",
            "PATH",
            "Workspace directory the file tools operate in (default: the current directory).",
        ),
    ),
    examples=(
        "snow-agent agent run --task 'Summarize notes/ and write summary.md' --json",
        "snow-agent agent run --config ./llm/models.yaml --model gpt-6-luna"
        " --task 'List the markdown files under notes/'",
    ),
    output=(
        "stdout: the final answer, then 'files:' with '  <path> (<change>)'"
        " rows or 'no files changed' (text mode); --json: {schema_version, ok,"
        " model:{id, provider, model}, reply, files:[{path, change}]}."
    ),
    errors=(
        ("invalid_task_input", "The --task text is empty."),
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
        " key files are refused."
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
        " and a turn runs until the model gives its final answer or fails"
        " (no per-turn request limit). Turn results list the files the turn"
        " created or modified as 'path (change)'. The model configuration"
        " is resolved from --config, then SNOW_AGENT_CONFIG_DIR/models.yaml,"
        " then ~/.snow-agent/models.yaml; it holds manual 'models' entries and"
        " provider sections saved by 'agent setup' or the TUI setup wizard."
        " Non-interactive callers can list catalog providers with 'agent"
        " providers', configure a provider and fetch its models with 'agent"
        " setup --provider ID --api-key-stdin' (passing the key on stdin), and"
        " run tasks with 'agent run'. Running 'snow-agent' with no arguments"
        " opens this agent's TUI in an interactive terminal."
    ),
    subcommands=(AGENT_PROVIDERS, AGENT_SETUP, AGENT_MODELS, AGENT_CHAT, AGENT_RUN),
)
